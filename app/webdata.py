"""Database reads for the website. Read-only, deterministic, no Streamlit and no network calls
beyond the database itself (CLAUDE.md: the website only reads our database).

The rules mirror the pricing code without importing it (that would pull the model stack onto
Streamlit Community Cloud):
- best price: highest decimal price per outcome among the Indiana books in
  config/bookmakers.yaml, from the match's most recent Odds API pull, snapshots outside the
  validator's overround bounds dropped (features.live.best_prices / load_live_snapshots);
- current value bets: the picks of each upcoming match's latest prediction, minus held ones; a
  pick is held when a stored news hold for its match has news newer than the sharp price that
  judged the pick (pricing.news_hold.events_after). Holds are stored by every pricing run and
  by the daily team-news step;
- injuries: by team and time, not by match_id (team-news / ESPN rows are a per-team change log),
  only rows marked ``applied`` (may be shown as fact).
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import yaml
from sqlalchemy import Engine, inspect, select

from oddsmaker.config import REPO_ROOT
from oddsmaker.db.models import (
    Injury,
    Match,
    NewsHold,
    OddsSnapshot,
    Pick,
    PickExplanation,
    Prediction,
    Team,
)
from oddsmaker.jobs.validate import DEFAULT_OVERROUND, OVERROUND_BOUNDS
from oddsmaker.players import normalize_name, same_player
from oddsmaker.pricing import cost, my_bets
from oddsmaker.pricing.params import LEGACY_RULES_VERSION, RulesVersion, load_pricing_params

OUTCOMES = ("H", "D", "A")
SIDES = ("home", "draw", "away")
FREEZE = datetime(2026, 11, 16, tzinfo=UTC)  # pricing rules v1 frozen; live results count from here
HORIZON_DAYS = 10  # matches shown: kickoffs in the next 10 days (the pricing job's window)
# Team-news and ESPN rows are written only when something changes and never say "back fit" when
# a player simply drops out of the news, so older rows are not shown as current. FPL writes an
# 'available' row when a player returns, so its rows need no cut-off.
NEWS_LOOKBACK = timedelta(days=10)
FORM_DAYS = 400  # results read for form: enough for the last 5 and this season's record
SMALL_SAMPLE = 100  # below this many settled picks the track record says the sample is small

BOOK_NAMES = {
    "draftkings": "DraftKings", "fanduel": "FanDuel", "betmgm": "BetMGM",
    "betrivers": "BetRivers", "espnbet": "theScore Bet", "hardrockbet": "Hard Rock Bet",
    "ballybet": "Bally Bet", "pinnacle": "Pinnacle", "kalshi": "Kalshi",
}
SOURCE_PRIORITY = ("fpl", "espn", "team_news")  # whose status wins when sources disagree
FPL_CREDIT = ("FPL", "https://fantasy.premierleague.com/")


def book_name(key: str) -> str:
    return BOOK_NAMES.get(key, key)


def load_books(root: Path = REPO_ROOT) -> tuple[str, tuple[str, ...]]:
    """(sharp book, Indiana books) from config/bookmakers.yaml."""
    cfg = yaml.safe_load((root / "config" / "bookmakers.yaml").read_text(encoding="utf-8"))
    return cfg["sharp"], tuple(cfg["books"])


def load_credits(root: Path = REPO_ROOT) -> dict[str, tuple[str, str]]:
    """Source -> (credit name, credit url) for team-news facts (config/news_sources.yaml)."""
    cfg = yaml.safe_load((root / "config" / "news_sources.yaml").read_text(encoding="utf-8"))
    out = {"fpl": FPL_CREDIT}
    for s in cfg.get("sources", []):
        key = "espn" if s.get("kind") == "espn_injuries" else "team_news"
        out[key] = (s["credit_name"], s["credit_url"])
    return out


def _columns(conn, model) -> list:
    """The model's columns that exist in the database. The read-only site cannot add columns,
    so a column added later (e.g. picks.rules_version, 2026-12-04) is simply skipped until a
    job's create_all has added it."""
    have = {c["name"] for c in inspect(conn).get_columns(model.__tablename__)}
    return [c for c in model.__table__.c if c.name in have]


def _frame(conn, stmt) -> pd.DataFrame:
    """Run a Core select through the ORM column types (so datetimes come back tz-aware UTC)."""
    res = conn.execute(stmt)
    df = pd.DataFrame(res.fetchall(), columns=list(res.keys()))
    for c in df.columns:
        if c.endswith(("_at", "_utc")) or c == "taken_at":
            df[c] = pd.to_datetime(df[c], utc=True)
    return df


def _in_bounds(df: pd.DataFrame) -> pd.DataFrame:
    """Drop snapshots outside the validator's per-book overround bounds (as pricing does)."""
    if df.empty:
        return df
    df = df[(df["home"] > 1) & (df["draw"] > 1) & (df["away"] > 1)]
    ovr = 1 / df["home"] + 1 / df["draw"] + 1 / df["away"]
    lo = df["bookmaker"].map(lambda b: OVERROUND_BOUNDS.get(b, DEFAULT_OVERROUND)[0])
    hi = df["bookmaker"].map(lambda b: OVERROUND_BOUNDS.get(b, DEFAULT_OVERROUND)[1])
    return df[(ovr >= lo) & (ovr <= hi)]


# --- upcoming matches ------------------------------------------------------------------------

@dataclass
class Board:
    """Everything the Value bets and Matches pages need, read in one go."""

    now: datetime
    matches: pd.DataFrame  # id, league, kickoff_utc, home_id, away_id, home, away
    predictions: pd.DataFrame  # every prediction of those matches (fair-odds history)
    latest: pd.DataFrame  # latest prediction per match, indexed by match_id
    snapshots: pd.DataFrame  # live Odds API + Kalshi snapshots before now and kickoff
    picks: pd.DataFrame  # picks of the latest predictions, with `held` and `explanation`
    holds: pd.DataFrame  # news_holds rows for those matches
    injuries: pd.DataFrame  # injury rows of the teams involved, taken before now
    books: tuple[str, ...] = ()
    sharp: str = "pinnacle"
    team_names: dict[str, str] = field(default_factory=dict)
    # past matches of the teams involved (kicked off before now, last FORM_DAYS): for "Why this
    # price". Rows without a score are kept, so a result that is not in yet is reported as such.
    results: pd.DataFrame = field(default_factory=pd.DataFrame)


def load_board(engine: Engine, now: datetime | None = None, days: int = HORIZON_DAYS,
               root: Path = REPO_ROOT) -> Board:
    now = now or datetime.now(UTC)
    sharp, books = load_books(root)
    with engine.connect() as conn:
        names = dict(conn.execute(select(Team.id, Team.name)).all())
        m = _frame(conn, select(Match.id, Match.league, Match.season, Match.kickoff_utc,
                                Match.home_id, Match.away_id).where(
            Match.status == "scheduled", Match.kickoff_utc > now,
            Match.kickoff_utc <= now + timedelta(days=days)).order_by(Match.kickoff_utc))
        ids = [int(i) for i in m["id"]] if not m.empty else []
        teams = sorted(set(m["home_id"]) | set(m["away_id"])) if ids else []
        # only the columns the database has: the read-only site cannot add p_elo_* / p_dc_*
        # (added 2026-11-28), so it also works against a database not migrated yet
        have = {c["name"] for c in inspect(conn).get_columns(Prediction.__tablename__)}
        pcols = [c for c in Prediction.__table__.c if c.name in have]
        preds = _frame(conn, select(*pcols).where(
            Prediction.match_id.in_(ids), Prediction.created_at <= now))
        snaps = _frame(conn, select(
            OddsSnapshot.match_id, OddsSnapshot.source, OddsSnapshot.bookmaker,
            OddsSnapshot.taken_at, OddsSnapshot.home, OddsSnapshot.draw, OddsSnapshot.away,
            OddsSnapshot.spread_home, OddsSnapshot.spread_draw, OddsSnapshot.spread_away).where(
            OddsSnapshot.match_id.in_(ids), OddsSnapshot.source.in_(("odds_api", "kalshi")),
            OddsSnapshot.kind.in_(("opening", "pre_close")), OddsSnapshot.taken_at <= now))
        holds = _frame(conn, select(NewsHold.__table__).where(NewsHold.match_id.in_(ids)))
        res = _frame(conn, select(Match.id, Match.season, Match.kickoff_utc, Match.home_id,
                                  Match.away_id, Match.home_goals, Match.away_goals).where(
            Match.home_id.in_(teams) | Match.away_id.in_(teams), Match.kickoff_utc < now,
            Match.kickoff_utc >= now - timedelta(days=FORM_DAYS)).order_by(Match.kickoff_utc))
        inj = _frame(conn, select(Injury.__table__).where(
            Injury.team_id.in_(teams), Injury.taken_at <= now).order_by(Injury.taken_at,
                                                                        Injury.id))
        latest = (preds.sort_values(["created_at", "id"]).groupby("match_id").tail(1)
                  .set_index("match_id")) if not preds.empty else preds
        latest_ids = [int(i) for i in latest["id"]] if not latest.empty else []
        picks = _frame(conn, select(*_columns(conn, Pick)).where(
            Pick.prediction_id.in_(latest_ids)))
        # pick_explanations is created by the first weekly review run (the read-only site
        # cannot create it); until then there are simply no explanations.
        expl = pd.DataFrame(columns=["pick_id", "sentence", "created_at"])
        if inspect(conn).has_table(PickExplanation.__tablename__) and not picks.empty:
            expl = _frame(conn, select(PickExplanation.pick_id, PickExplanation.sentence,
                                       PickExplanation.created_at).where(
                PickExplanation.pick_id.in_([int(i) for i in picks["id"]])))
    if not m.empty:
        m["home"] = m["home_id"].map(names).fillna(m["home_id"])
        m["away"] = m["away_id"].map(names).fillna(m["away_id"])
    if not snaps.empty:
        kick = snaps["match_id"].map(m.set_index("id")["kickoff_utc"])
        snaps = _in_bounds(snaps[snaps["taken_at"] < kick])
    picks = _attach_picks(picks, preds, holds, expl)
    return Board(now, m, preds, latest, snaps, picks, holds, inj, books, sharp, names, res)


def last_update(board: Board):
    """When our data last changed: the newest prediction or odds snapshot on the board, or
    None when there is neither."""
    times = [board.latest["created_at"].max() if not board.latest.empty else None,
             board.snapshots["taken_at"].max() if not board.snapshots.empty else None]
    times = [t for t in times if t is not None and not pd.isna(t)]
    return max(times) if times else None


def _attach_picks(picks: pd.DataFrame, preds: pd.DataFrame, holds: pd.DataFrame,
                  expl: pd.DataFrame) -> pd.DataFrame:
    if picks.empty:
        return picks.assign(match_id=pd.Series(dtype=int), held=pd.Series(dtype=bool),
                            explanation=pd.Series(dtype=object))
    picks = picks.merge(preds[["id", "match_id"]].rename(columns={"id": "prediction_id"}),
                        on="prediction_id", how="left")
    picks["held"] = [is_held(r.match_id, r.sharp_taken_at, holds)
                     for r in picks.itertuples()]
    if not expl.empty:
        newest = expl.sort_values("created_at").groupby("pick_id")["sentence"].last()
        picks["explanation"] = picks["id"].map(newest)
    else:
        picks["explanation"] = None
    return picks


def is_held(match_id: int, sharp_taken_at, holds: pd.DataFrame) -> bool:
    """A pick is held while a stored hold for its match has news newer than the pick's deciding
    sharp price (no known sharp time: held on any news). Same rule as news_hold.events_after."""
    if holds.empty:
        return False
    ev = holds.loc[holds["match_id"] == match_id, "event_at"]
    if ev.empty:
        return False
    if sharp_taken_at is None or pd.isna(sharp_taken_at):
        return True
    return bool((ev > pd.Timestamp(sharp_taken_at)).any())


def held_outcomes(board: Board, match_id: int) -> set[str]:
    """Outcomes on news hold for a match: held picks plus outcomes in unreleased hold rows
    (a held outcome gets no pick, so the hold row is the only trace of it)."""
    out = set(board.picks.loc[(board.picks["match_id"] == match_id) & board.picks["held"],
                              "outcome"]) if not board.picks.empty else set()
    if not board.holds.empty:
        h = board.holds[(board.holds["match_id"] == match_id)
                        & board.holds["released_at"].isna()]
        for s in h["held_outcomes"]:
            out |= set(str(s).split(","))
    return out & set(OUTCOMES)


def latest_pull(board: Board, match_id: int) -> pd.DataFrame:
    """Indiana books' rows from the match's most recent Odds API pull."""
    s = board.snapshots
    if s.empty:
        return s
    s = s[(s["match_id"] == match_id) & (s["source"] == "odds_api")
          & s["bookmaker"].isin(board.books)]
    return s[s["taken_at"] == s["taken_at"].max()] if not s.empty else s


def best_prices(board: Board, match_id: int) -> dict[str, tuple[float, str] | None]:
    """Outcome -> (best decimal price, bookmaker) among the Indiana books, or None."""
    pull = latest_pull(board, match_id)
    out: dict[str, tuple[float, str] | None] = {}
    for o, side in zip(OUTCOMES, SIDES, strict=True):
        if pull.empty or pull[side].isna().all():
            out[o] = None
            continue
        i = pull[side].idxmax()
        out[o] = (float(pull.at[i, side]), str(pull.at[i, "bookmaker"]))
    return out


def priced_within(board: Board, days: int) -> int:
    """Matches kicking off in the next `days` days that have a fair price (a prediction)."""
    if board.matches.empty or board.latest.empty:
        return 0
    soon = board.matches[board.matches["kickoff_utc"] <= pd.Timestamp(board.now)
                         + pd.Timedelta(days=days)]
    return int(soon["id"].astype(int).isin(board.latest.index).sum())


def next_kickoffs(board: Board, n: int = 4) -> list[dict]:
    """The next `n` matches by kickoff, each with its fair probabilities (None if unpriced)."""
    if board.matches.empty:
        return []
    out = []
    for _, m in board.matches.sort_values(["kickoff_utc", "id"]).head(n).iterrows():
        mid = int(m["id"])
        priced = not board.latest.empty and mid in board.latest.index
        probs = fair_probs(board.latest.loc[mid]) if priced else None
        out.append({"id": mid, "league": m["league"], "kickoff_utc": m["kickoff_utc"],
                    "home": m["home"], "away": m["away"], "probs": probs})
    return out


def fair_probs(pred) -> dict[str, float]:
    return {"H": float(pred["p_final_h"]), "D": float(pred["p_final_d"]),
            "A": float(pred["p_final_a"])}


@dataclass
class OutcomeRow:
    outcome: str
    label: str
    p_fair: float
    best: tuple[float, str] | None
    edge: float | None  # p_fair * best price - 1
    value_tag: bool  # edge >= MIN_EV
    is_pick: bool  # a current, unheld value bet
    held: bool


def match_card(board: Board, match: pd.Series, min_ev: float) -> list[OutcomeRow]:
    """Home/draw/away rows for one match card (empty if the match has no prediction yet)."""
    mid = int(match["id"])
    if board.latest.empty or mid not in board.latest.index:
        return []
    probs = fair_probs(board.latest.loc[mid])
    best = best_prices(board, mid)
    held = held_outcomes(board, mid)
    picks = board.picks[(board.picks["match_id"] == mid) & ~board.picks["held"]] \
        if not board.picks.empty else board.picks
    picked = set(picks["outcome"]) if not picks.empty else set()
    labels = {"H": match["home"], "D": "Draw", "A": match["away"]}
    rows = []
    for o in OUTCOMES:
        b = best[o]
        edge = probs[o] * b[0] - 1 if b else None
        rows.append(OutcomeRow(o, labels[o], probs[o], b, edge,
                               edge is not None and edge >= min_ev - 1e-12,
                               o in picked, o in held))
    return rows


def all_book_prices(board: Board, match_id: int) -> pd.DataFrame:
    """Latest price of every book (Indiana books, Pinnacle, Kalshi midpoint) for a match."""
    s = board.snapshots
    if s.empty:
        return pd.DataFrame(columns=["book", "taken_at", "home", "draw", "away"])
    s = s[s["match_id"] == match_id].sort_values("taken_at")
    last = s.groupby(["source", "bookmaker"]).tail(1).copy()
    order = {b: i for i, b in enumerate((*board.books, board.sharp, "kalshi"))}
    last["order"] = last["bookmaker"].map(order).fillna(99)
    last["book"] = last["bookmaker"].map(
        lambda b: f"{book_name(b)} (sharp, not offered in Indiana)" if b == board.sharp
        else f"{book_name(b)} (exchange midpoint)" if b == "kalshi" else book_name(b))
    return last.sort_values("order")[["book", "taken_at", "home", "draw", "away"]]


# --- what a bet costs (pricing/cost.py) -------------------------------------------------------

RANKING_DAYS = 30  # the Sportsbooks page ranks books over the last 30 days of pulls


def book_costs(board: Board, match_id: int) -> pd.DataFrame:
    """Cost of a $100 bet at each Indiana book's latest price for one match, against the fair
    probabilities the match card shows. Index: bookmaker key, in config order; columns H, D, A
    (None where the book has no price); empty if the match has no fair price or no pull."""
    pull = latest_pull(board, match_id)
    if pull.empty or board.latest.empty or match_id not in board.latest.index:
        return pd.DataFrame(columns=list(OUTCOMES))
    probs = fair_probs(board.latest.loc[match_id])
    rows = {}
    for r in pull.itertuples(index=False):
        rows[r.bookmaker] = {o: cost.cost_per_100(probs[o], getattr(r, side))
                             for o, side in zip(OUTCOMES, SIDES, strict=True)}
    order = [b for b in board.books if b in rows]
    return pd.DataFrame.from_dict(rows, orient="index", columns=list(OUTCOMES)).loc[order]


def cheapest_book(costs: pd.DataFrame) -> tuple[str, float] | None:
    """(bookmaker, average cost per $100 over the three outcomes) of the book that is cheapest
    across the whole match, among books pricing all three; None if none does."""
    full = costs.dropna()
    if full.empty:
        return None
    avg = full.astype(float).mean(axis=1)
    return str(avg.idxmin()), float(avg.min())


def board_costs(board: Board) -> tuple[float | None, float | None, int]:
    """Over every upcoming priced outcome: (average cost per $100 across all Indiana book
    prices, average cost at the cheapest book for each outcome, outcomes counted)."""
    every, best = [], []
    if board.matches.empty:
        return None, None, 0
    for mid in board.matches["id"].astype(int):
        c = book_costs(board, mid)
        if c.empty:
            continue
        for o in OUTCOMES:
            col = c[o].dropna().astype(float)
            if col.empty:
                continue
            every.extend(col.tolist())
            best.append(float(col.min()))
    if not best:
        return None, None, 0
    return float(np.mean(every)), float(np.mean(best)), len(best)


def load_book_ranking(engine: Engine, now: datetime | None = None, days: int = RANKING_DAYS,
                      root: Path = REPO_ROOT) -> pd.DataFrame:
    """The Indiana books ranked by average cost per $100 over the last ``days`` days of Odds API
    pulls (before kickoff). Each price is measured against our latest fair probability made at
    or before the pull. Columns: bookmaker, book, cost, margin, prices, matches, pulls; cheapest
    first. Books with no priced outcome in the window are left out."""
    now = now or datetime.now(UTC)
    _, books = load_books(root)
    cols = ["bookmaker", "book", "cost", "margin", "prices", "matches", "pulls"]
    since = now - timedelta(days=days)
    with engine.connect() as conn:
        s = _frame(conn, select(
            OddsSnapshot.match_id, OddsSnapshot.bookmaker, OddsSnapshot.taken_at,
            OddsSnapshot.home, OddsSnapshot.draw, OddsSnapshot.away, Match.kickoff_utc).join(
            Match, Match.id == OddsSnapshot.match_id).where(
            OddsSnapshot.source == "odds_api", OddsSnapshot.bookmaker.in_(books),
            OddsSnapshot.kind.in_(("opening", "pre_close")), OddsSnapshot.taken_at >= since,
            OddsSnapshot.taken_at <= now))
        s = s[s["taken_at"] < s["kickoff_utc"]] if not s.empty else s
        ids = sorted({int(i) for i in s["match_id"]}) if not s.empty else []
        p = _frame(conn, select(Prediction.match_id, Prediction.created_at, Prediction.p_final_h,
                                Prediction.p_final_d, Prediction.p_final_a).where(
            Prediction.match_id.in_(ids), Prediction.created_at <= now))
    s = _in_bounds(s)
    if s.empty or p.empty:
        return pd.DataFrame(columns=cols)
    # our latest fair probabilities at or before each pull (no later knowledge)
    s = pd.merge_asof(s.sort_values("taken_at"), p.sort_values("created_at"),
                      left_on="taken_at", right_on="created_at", by="match_id",
                      direction="backward").dropna(subset=["p_final_h"])
    if s.empty:
        return pd.DataFrame(columns=cols)
    long = pd.concat([
        pd.DataFrame({"bookmaker": s["bookmaker"], "match_id": s["match_id"],
                      "taken_at": s["taken_at"],
                      "cost": [cost.cost_per_100(q, d) for q, d in zip(
                          s[f"p_final_{o.lower()}"], s[side], strict=True)]})
        for o, side in zip(OUTCOMES, SIDES, strict=True)], ignore_index=True).dropna()
    s = s.assign(margin=[cost.margin(h, d, a) for h, d, a in zip(
        s["home"], s["draw"], s["away"], strict=True)])
    out = []
    for b, g in long.groupby("bookmaker"):
        snaps = s[s["bookmaker"] == b]
        out.append({"bookmaker": b, "book": book_name(b), "cost": float(g["cost"].mean()),
                    "margin": float(snaps["margin"].mean()), "prices": len(g),
                    "matches": int(g["match_id"].nunique()),
                    "pulls": int(snaps[["match_id", "taken_at"]].drop_duplicates().shape[0])})
    return pd.DataFrame(out, columns=cols).sort_values(["cost", "book"], ignore_index=True)


def line_history(board: Board, match_id: int, outcome: str) -> pd.DataFrame:
    """Long table (taken_at, line, decimal) for the line-movement chart: every book's price for
    one outcome over time, plus our fair odds from each prediction."""
    side = SIDES[OUTCOMES.index(outcome)]
    s = board.snapshots
    parts = []
    if not s.empty:
        s = s[s["match_id"] == match_id]
        parts.append(pd.DataFrame({"taken_at": s["taken_at"],
                                   "line": s["bookmaker"].map(book_name),
                                   "decimal": s[side]}))
    p = board.predictions
    if not p.empty:
        p = p[p["match_id"] == match_id]
        col = {"H": "p_final_h", "D": "p_final_d", "A": "p_final_a"}[outcome]
        parts.append(pd.DataFrame({"taken_at": p["created_at"], "line": "Our fair odds",
                                   "decimal": 1 / p[col]}))
    if not parts:
        return pd.DataFrame(columns=["taken_at", "line", "decimal"])
    return pd.concat(parts, ignore_index=True).dropna().sort_values("taken_at")


# --- why this price --------------------------------------------------------------------------
# A fixed template over stored numbers: no LLM, no network. Each sentence states what the data
# shows; a part whose data is missing is left out or says it is not available.

AGREE_PTS = 0.03  # model and market "agree" when every outcome is within 3 percentage points
MAX_KEY_NAMED = 3  # key absentees named per team before "and n more"
SHARP_NAMES = {"odds_api:pinnacle": "Pinnacle", "kalshi:kalshi": "Kalshi"}


@dataclass
class Sentence:
    label: str  # short line label: Market, Models, Form, Team news, Line movement
    text: str  # plain text; the page escapes it
    credits: list[tuple[str, str | None]] = field(default_factory=list)  # (name, url) sources


def _decimal(x: float) -> str:
    return f"{x:.2f}"


def _pct0(p: float) -> str:
    return f"{p * 100:.0f}%"


def _probs(row, prefix: str) -> dict[str, float] | None:
    vals = [row.get(f"{prefix}_{o.lower()}") for o in OUTCOMES]
    if any(v is None or pd.isna(v) for v in vals):
        return None
    return dict(zip(OUTCOMES, (float(v) for v in vals), strict=True))


def _favorite(p: dict[str, float]) -> str:
    """The team (H or A) with the higher probability; the draw is never called the favorite."""
    return "H" if p["H"] >= p["A"] else "A"


def _order(p: dict[str, float]) -> list[str]:
    """Outcomes from likeliest to least likely (ties: home, draw, away)."""
    return sorted(OUTCOMES, key=lambda k: -p[k])


def _three(p: dict[str, float], order: list[str], names: dict[str, str]) -> str:
    label = {"H": names["H"], "A": names["A"], "D": "draw"}
    text = ", ".join(f"{label[k]} {_pct0(p[k])}" for k in order)
    return text[0].upper() + text[1:]


def _market_sentence(p: dict[str, float], names: dict[str, str], source: str | None) -> str:
    src = SHARP_NAMES.get(source or "")
    tail = (" (Pinnacle, margin removed)" if src == "Pinnacle"
            else " (Kalshi midpoint)" if src == "Kalshi" else "")
    return _three(p, _order(p), names) + tail


def _lean(pm: dict[str, float], ps: dict[str, float]) -> str | None:
    """None when every outcome is within AGREE_PTS of the market, else the outcome (H/D/A) the
    model rates highest above the market."""
    diff = {k: pm[k] - ps[k] for k in OUTCOMES}
    if max(abs(v) for v in diff.values()) <= AGREE_PTS + 1e-9:
        return None
    return max(OUTCOMES, key=lambda k: diff[k])


def _model_sentence(pm: dict[str, float], ps: dict[str, float] | None, names: dict[str, str],
                    version: str, elo: dict[str, float] | None = None,
                    dc: dict[str, float] | None = None) -> str:
    order = _order(ps or pm)  # same order as the Market line, so the two read side by side
    label = {"H": names["H"], "A": names["A"], "D": "the draw"}

    def three(p):
        return _three(p, order, names)

    if elo is not None and dc is not None:  # component models stored (predictions since 11-28)
        head = f"Elo: {three(elo)} · Dixon-Coles: {three(dc)}"
        if ps is None:
            return head
        le, ld = _lean(elo, ps), _lean(dc, ps)
        if le is None and ld is None:
            return head + "; both in line with the market"
        if le == ld:
            return head + f"; both lean more towards {label[le]} than the market"
        e = "Elo agrees with the market" if le is None else f"Elo leans towards {label[le]}"
        d = ("Dixon-Coles agrees with it" if ld is None
             else f"Dixon-Coles leans towards {label[ld]}")
        return head + f"; {e}, {d}"
    head = three(pm) + (" (average of Elo and Dixon-Coles)"
                        if "elo_dc_avg" in (version or "") else "")
    if ps is None:
        return head
    lean = _lean(pm, ps)
    if lean is None:
        return head + "; in line with the market"
    return head + (f"; leans towards {label[lean]} ({_pct0(pm[lean])} against the market's "
                   f"{_pct0(ps[lean])})")


def _team_form(results: pd.DataFrame, team_id: str, venue: str, season: str) -> str | None:
    """'W 2-0, D 1-1, L 0-1 (home this season W3 D1 L0)' for one team, or None when it has no
    past match on record. Latest first; scores are the team's goals first."""
    r = results[(results["home_id"] == team_id) | (results["away_id"] == team_id)]
    if r.empty:
        return None
    last = r.sort_values("kickoff_utc").tail(5).iloc[::-1]
    bits = []
    for x in last.itertuples():
        if pd.isna(x.home_goals) or pd.isna(x.away_goals):  # kicked off, score not stored yet
            bits.append("score not in yet")
            continue
        gf, ga = ((x.home_goals, x.away_goals) if x.home_id == team_id
                  else (x.away_goals, x.home_goals))
        bits.append(f"{'W' if gf > ga else 'D' if gf == ga else 'L'} {gf:.0f}-{ga:.0f}")
    text = ", ".join(bits)
    side = "home_id" if venue == "home" else "away_id"
    s = results[(results[side] == team_id) & (results["season"] == season)
                & results["home_goals"].notna() & results["away_goals"].notna()]
    if s.empty:
        return f"{text} (no {venue} result this season yet)"
    gf = s["home_goals"] if venue == "home" else s["away_goals"]
    ga = s["away_goals"] if venue == "home" else s["home_goals"]
    rec = f"W{int((gf > ga).sum())} D{int((gf == ga).sum())} L{int((gf < ga).sum())}"
    return f"{text} ({venue} this season {rec})"


def _form_sentence(results: pd.DataFrame, match, names: dict[str, str]) -> str:
    none = "Not available for either team"
    if results.empty:
        return none
    season = str(match["season"])
    h = _team_form(results, match["home_id"], "home", season)
    a = _team_form(results, match["away_id"], "away", season)
    if h is None and a is None:
        return none
    na = "no recent results available"
    return f"{names['H']} {h or na} · {names['A']} {a or na}"


def _news_phrase(team: str, rows: list[dict]) -> str:
    n = len(rows)
    if not n:
        return f"{team} none listed"
    text = f"{team} {n} out or doubtful"
    key = [r for r in rows if r["importance"] == "key"]
    if not key:
        return text + ", none of them key"
    named = ", ".join(f"{r['player']} {r['status']}" for r in key[:MAX_KEY_NAMED])
    more = f", {len(key) - MAX_KEY_NAMED} more" if len(key) > MAX_KEY_NAMED else ""
    return text + f" (key: {named}{more})"


def _news_sentence(board: Board, match, names: dict[str, str],
                   credits: dict[str, tuple[str, str]]) -> Sentence:
    cutoff = min(pd.Timestamp(board.now), pd.Timestamp(match["kickoff_utc"]))
    h = injuries_as_of(board.injuries, match["home_id"], cutoff, credits)
    a = injuries_as_of(board.injuries, match["away_id"], cutoff, credits)
    if not h and not a:
        return Sentence("Team news", "Neither team has a player listed out or doubtful")
    src = list(dict.fromkeys(c for r in (*h, *a) for c in r["credits"]))
    text = f"{_news_phrase(names['H'], h)} · {_news_phrase(names['A'], a)}"
    return Sentence("Team news", text, src)


def _when(ts, now) -> str:
    ts, now = pd.Timestamp(ts), pd.Timestamp(now)
    days = (now.normalize() - ts.normalize()).days
    if days <= 0:
        return "earlier today"
    if days == 1:
        return "yesterday"
    if days < 7:
        return f"{ts:%A}"
    return f"{ts.day} {ts:%b}"


def _movement_sentence(board: Board, match_id: int, fav: str, names: dict[str, str],
                       source: str | None, fmt_odds: Callable[[float], str]) -> str | None:
    if not source or ":" not in source or board.snapshots.empty:
        return None
    src, book = source.split(":", 1)
    side = SIDES[OUTCOMES.index(fav)]
    s = board.snapshots
    s = s[(s["match_id"] == match_id) & (s["source"] == src) & (s["bookmaker"] == book)]
    s = s.dropna(subset=[side]).sort_values("taken_at")
    label = SHARP_NAMES.get(source, book_name(book))
    if s.empty:
        return None
    if len(s) == 1:
        return f"None yet: one {label} price so far"
    first, last = s.iloc[0], s.iloc[-1]
    a, b = fmt_odds(float(first[side])), fmt_odds(float(last[side]))
    when = _when(first["taken_at"], board.now)
    where = f"{names[fav]}'s {label} price"
    if a == b:
        return f"{where} unchanged at {a} since {when}"
    verb = "shortened" if last[side] < first[side] else "drifted"
    return f"{where} {verb} from {a} to {b} since {when}"


def why_this_price(board: Board, match, credits: dict[str, tuple[str, str]],
                   fmt_odds: Callable[[float], str] = _decimal) -> list[Sentence]:
    """3-5 short labeled lines on a match's price from stored numbers only: the market's view,
    our models' view, form, team news and line movement. Empty if the match is not priced."""
    mid = int(match["id"])
    if board.latest.empty or mid not in board.latest.index:
        return []
    pred = board.latest.loc[mid]
    names = {"H": str(match["home"]), "A": str(match["away"])}
    ps, pm = _probs(pred, "p_sharp"), _probs(pred, "p_model")
    source = pred.get("sharp_source")
    source = None if source is None or pd.isna(source) else str(source)
    out = []
    if ps is not None:
        out.append(Sentence("Market", _market_sentence(ps, names, source)))
    else:
        out.append(Sentence("Market", "Not available for this match"))
    if pm is not None:
        out.append(Sentence("Models", _model_sentence(pm, ps, names, str(pred.get("model_version")),
                                            _probs(pred, "p_elo"), _probs(pred, "p_dc"))))
    out.append(Sentence("Form", _form_sentence(board.results, match, names)))
    out.append(_news_sentence(board, match, names, credits))
    fav = _favorite(ps or pm or fair_probs(pred))
    mv = _movement_sentence(board, mid, fav, names, source, fmt_odds)
    if mv:
        out.append(Sentence("Line movement", mv))
    return out


# --- value bets ------------------------------------------------------------------------------

def current_value_bets(board: Board) -> pd.DataFrame:
    """Current, unheld value bets with everything the Value bets page shows."""
    cols = ["match_id", "league", "kickoff_utc", "match", "pick", "p_fair", "price", "book",
            "ev", "stake_frac", "sharp_source", "sharp_taken_at", "explanation"]
    if board.picks.empty:
        return pd.DataFrame(columns=cols)
    p = board.picks[~board.picks["held"]]
    m = board.matches.set_index("id")
    rows = []
    for r in p.itertuples():
        if r.match_id not in m.index:
            continue
        mt = m.loc[r.match_id]
        rows.append({
            "match_id": r.match_id, "league": mt["league"], "kickoff_utc": mt["kickoff_utc"],
            "match": f"{mt['home']} vs {mt['away']}",
            "pick": "Draw" if r.outcome == "D" else
            f"{mt['home'] if r.outcome == 'H' else mt['away']} to win",
            # EV = p_final * price - 1 for the decision price, so this is the p_final that judged it
            "p_fair": (r.ev + 1) / r.price, "price": r.price, "book": book_name(r.bookmaker),
            "ev": r.ev, "stake_frac": r.stake_frac, "sharp_source": r.sharp_source,
            "sharp_taken_at": r.sharp_taken_at, "explanation": r.explanation})
    return pd.DataFrame(rows, columns=cols).sort_values("kickoff_utc", ignore_index=True)


# --- injuries --------------------------------------------------------------------------------

def _source_key(row) -> str:
    if row["source"] in ("fpl", "espn", "team_news"):
        return row["source"]
    # pre-Phase-5 rows: NULL source with the FPL URL (owner decision 2026-11-27)
    return "fpl" if "fantasy.premierleague.com" in str(row["source_url"] or "") else "other"


def injuries_as_of(injuries: pd.DataFrame, team_id: str, cutoff: datetime,
                   credits: dict[str, tuple[str, str]]) -> list[dict]:
    """Absences considered for a team as of ``cutoff`` (kickoff, or now if earlier).

    Per source and player the latest record before the cutoff decides; it is shown only if it
    is marked applied and says out or doubtful (team-news / ESPN rows only if taken in the last
    NEWS_LOOKBACK). Players listed by several sources are merged (FPL's status wins, then
    ESPN's, then Sports Mole's) and every source is credited with a link.
    """
    if injuries.empty:
        return []
    cutoff = pd.Timestamp(cutoff)
    r = injuries[(injuries["team_id"] == team_id) & (injuries["taken_at"] <= cutoff)].copy()
    if r.empty:
        return []
    r["src"] = r.apply(_source_key, axis=1)
    r = r[r["src"] != "other"]
    r["key"] = r["player"].map(normalize_name)
    r = r.sort_values(["taken_at", "id"]).groupby(["src", "key"]).tail(1)
    r = r[r["applied"].astype(bool) & r["status"].isin(("out", "doubtful"))]
    r = r[(r["src"] == "fpl") | (r["taken_at"] >= cutoff - NEWS_LOOKBACK)]
    r = r.astype(object).where(r.notna(), None)  # missing reason / return: None, not NaN
    groups: list[list[dict]] = []
    for rec in r.to_dict("records"):
        g = next((g for g in groups if same_player(g[0]["player"], rec["player"])), None)
        if g is None:
            groups.append([rec])
        else:
            g.append(rec)
    out = []
    for g in groups:
        g.sort(key=lambda x: SOURCE_PRIORITY.index(x["src"]))
        lead = g[0]
        links = []
        for x in g:
            name, url = credits.get(x["src"], (x["src"], None))
            # Sports Mole: link the preview page the fact came from; FPL / ESPN: their sites
            # (their source_url is an API endpoint).
            if x["src"] == "team_news" and x["source_url"]:
                url = x["source_url"]
            links.append((name, url))
        out.append({"player": lead["player"], "status": lead["status"],
                    "reason": lead["reason"], "expected_return": lead["expected_return"],
                    "importance": next((x["importance"] for x in g if x["importance"]), None),
                    "credits": list(dict.fromkeys(links))})
    return sorted(out, key=lambda x: (x["status"] != "out", x["player"]))


# --- track record ----------------------------------------------------------------------------

def rules_periods() -> tuple[RulesVersion, ...]:
    """The pricing rules versions, oldest first (config/pricing.yaml rules_history): v1 = MIN_EV
    3% from 2026-11-16, v2 = 1% from 2026-12-04. Only MIN_EV differs."""
    params = load_pricing_params()
    if params.rules_history:
        return tuple(params.rules_history)
    return (params.current_rules,)


@dataclass
class TrackRecord:
    picks: pd.DataFrame  # one row per distinct (match, outcome) pick made since the freeze
    made: int
    settled: int
    wins: int
    voids: int
    pending: int
    flat_roi: float | None
    kelly_roi: float | None
    clv_mean: float | None
    clv_n: int
    beat_close: float | None  # share of settled picks priced above the book's closing price
    beat_close_n: int
    pick_calibration: pd.DataFrame
    fair_calibration: pd.DataFrame
    fair_matches: int
    rules: str | None = None  # the pricing rules version these picks were made under (None: all)


def calibration(p: np.ndarray, y: np.ndarray, width: float = 0.1) -> pd.DataFrame:
    """Bins of predicted probability: mean predicted, observed frequency, count."""
    cols = ["bin", "predicted", "observed", "n"]
    if len(p) == 0:
        return pd.DataFrame(columns=cols)
    edges = np.arange(0, 1 + width / 2, width)
    idx = np.clip(np.digitize(p, edges) - 1, 0, len(edges) - 2)
    rows = []
    for b in np.unique(idx):
        sel = idx == b
        rows.append({"bin": f"{edges[b]:.0%}-{edges[b + 1]:.0%}",
                     "predicted": float(p[sel].mean()), "observed": float(y[sel].mean()),
                     "n": int(sel.sum())})
    return pd.DataFrame(rows, columns=cols)


def _load_picks(conn, since: datetime | None, until: datetime | None = None,
                rules: str | None = None) -> pd.DataFrame:
    """Value bets made from ``since`` to before ``until`` (None: no limit), the earliest pick of
    each match + outcome only (later ticks repeat the same bet), with match, pick and p_fair
    added. ``rules``: only picks made under that pricing rules version (picks.rules_version;
    NULL, or a database without the column yet, is v1)."""
    names = dict(conn.execute(select(Team.id, Team.name)).all())
    has_rules = any(c.name == "rules_version" for c in _columns(conn, Pick))
    q = (select(Pick.id, Pick.outcome, Pick.bookmaker, Pick.price, Pick.ev, Pick.stake_frac,
                Pick.closing_price, Pick.clv, Pick.result, Prediction.match_id,
                Prediction.created_at, Match.league, Match.kickoff_utc, Match.home_id,
                Match.away_id, Match.home_goals, Match.away_goals,
                *([Pick.rules_version] if has_rules else []))
         .join(Prediction, Pick.prediction_id == Prediction.id)
         .join(Match, Match.id == Prediction.match_id))
    if since is not None:
        q = q.where(Prediction.created_at >= since)
    if until is not None:
        q = q.where(Prediction.created_at < until)
    picks = _frame(conn, q)
    if "rules_version" not in picks.columns:
        picks["rules_version"] = LEGACY_RULES_VERSION
    picks["rules_version"] = picks["rules_version"].fillna(LEGACY_RULES_VERSION)
    if rules is not None:
        picks = picks[picks["rules_version"] == rules].reset_index(drop=True)
    if picks.empty:
        return picks
    picks = (picks.sort_values(["created_at", "id"])
             .groupby(["match_id", "outcome"]).head(1).reset_index(drop=True))
    picks["home"] = picks["home_id"].map(names).fillna(picks["home_id"])
    picks["away"] = picks["away_id"].map(names).fillna(picks["away_id"])
    picks["match"] = picks["home"] + " vs " + picks["away"]
    picks["pick"] = np.where(picks["outcome"] == "D", "Draw",
                             np.where(picks["outcome"] == "H", picks["home"],
                                      picks["away"]) + " to win")
    picks["p_fair"] = (picks["ev"] + 1) / picks["price"]
    return picks


def load_pick_history(engine: Engine) -> pd.DataFrame:
    """Every value bet ever made (the Value bets page's history), newest first, with the rules
    version it was made under. Picks before the freeze and each rules version's picks are
    deduplicated separately, so each Track record pick is listed at the same price as there."""
    with engine.connect() as conn:
        groups = [_load_picks(conn, None, FREEZE)]
        for r in rules_periods():
            groups.append(_load_picks(conn, max(r.start, FREEZE), rules=r.version))
    parts = [x for x in groups if not x.empty]
    if not parts:
        return groups[-1]
    picks = pd.concat(parts, ignore_index=True)
    return picks.sort_values(["created_at", "id"], ascending=False, ignore_index=True)


def load_track_record(engine: Engine, since: datetime = FREEZE, rules: str | None = None,
                      fair_since: datetime = FREEZE) -> TrackRecord:
    """Live picks made since ``since`` (under the ``rules`` version only, when given). The fair
    odds calibration does not depend on the value-bet threshold, so it always counts every
    finished match since ``fair_since`` (the first freeze)."""
    with engine.connect() as conn:
        picks = _load_picks(conn, since, rules=rules)
        fm = _frame(conn, select(Match.id, Match.kickoff_utc, Match.home_goals,
                                 Match.away_goals).where(
            Match.status == "finished", Match.kickoff_utc >= fair_since,
            Match.home_goals.is_not(None)))
        fp = _frame(conn, select(Prediction.match_id, Prediction.created_at, Prediction.id,
                                 Prediction.p_final_h, Prediction.p_final_d,
                                 Prediction.p_final_a).where(
            Prediction.match_id.in_([int(i) for i in fm["id"]] if not fm.empty else [])))
    settled = picks[picks["result"].isin(("win", "loss"))] if not picks.empty else picks
    profit = np.where(settled["result"] == "win", settled["price"] - 1, -1.0) \
        if not settled.empty else np.array([])
    stake = settled["stake_frac"].to_numpy() if not settled.empty else np.array([])
    clv = picks["clv"].dropna() if not picks.empty else pd.Series(dtype=float)
    bc = settled.dropna(subset=["closing_price"]) if not settled.empty else settled
    pick_cal = calibration(settled["p_fair"].to_numpy(),
                           (settled["result"] == "win").to_numpy(dtype=float)) \
        if not settled.empty else calibration(np.array([]), np.array([]))
    fair_cal, n_fair = _fair_calibration(fm, fp)
    return TrackRecord(
        picks=picks, made=len(picks), settled=len(settled),
        wins=int((settled["result"] == "win").sum()) if not settled.empty else 0,
        voids=int((picks["result"] == "void").sum()) if not picks.empty else 0,
        pending=int(picks["result"].isna().sum()) if not picks.empty else 0,
        flat_roi=float(profit.mean()) if len(profit) else None,
        kelly_roi=float((stake * profit).sum() / stake.sum()) if stake.sum() > 0 else None,
        clv_mean=float(clv.mean()) if len(clv) else None, clv_n=len(clv),
        beat_close=float((bc["price"] > bc["closing_price"]).mean()) if len(bc) else None,
        beat_close_n=len(bc), pick_calibration=pick_cal, fair_calibration=fair_cal,
        fair_matches=n_fair, rules=rules)


def _fair_calibration(fm: pd.DataFrame, fp: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    """Calibration of our fair probabilities: the last prediction before kickoff of every
    finished match since the freeze, all three outcomes."""
    if fm.empty or fp.empty:
        return calibration(np.array([]), np.array([])), 0
    fp = fp.merge(fm.rename(columns={"id": "match_id"}), on="match_id")
    fp = fp[fp["created_at"] < fp["kickoff_utc"]]
    last = fp.sort_values(["created_at", "id"]).groupby("match_id").tail(1)
    if last.empty:
        return calibration(np.array([]), np.array([])), 0
    p = last[["p_final_h", "p_final_d", "p_final_a"]].to_numpy()
    hg, ag = last["home_goals"].to_numpy(), last["away_goals"].to_numpy()
    y = np.stack([hg > ag, hg == ag, hg < ag], axis=1).astype(float)
    return calibration(p.ravel(), y.ravel()), len(last)


# --- My bets (the owner's own bets; docs/site.md) --------------------------------------------

BET_WINDOW_DAYS = 14  # the form offers matches kicking off from 14 days ago to 14 days ahead


def load_bet_choices(engine: Engine, now: datetime, include: list[int] | tuple = (),
                     days: int = BET_WINDOW_DAYS) -> pd.DataFrame:
    """Matches a bet can be logged on: kickoff within ``days`` either side of now, plus the
    matches in ``include`` (the bets already logged, so editing one keeps its match). Columns:
    id, league, kickoff_utc, status, home, away, label."""
    with engine.connect() as conn:
        names = dict(conn.execute(select(Team.id, Team.name)).all())
        cond = (Match.kickoff_utc >= now - timedelta(days=days)) & (
            Match.kickoff_utc <= now + timedelta(days=days))
        if include:
            cond = cond | Match.id.in_([int(i) for i in include])
        m = _frame(conn, select(Match.id, Match.league, Match.kickoff_utc, Match.status,
                                Match.home_id, Match.away_id).where(cond)
                   .order_by(Match.kickoff_utc, Match.id))
    if m.empty:
        return pd.DataFrame(columns=["id", "league", "kickoff_utc", "status", "home", "away",
                                     "label"])
    m["home"] = m["home_id"].map(names).fillna(m["home_id"])
    m["away"] = m["away_id"].map(names).fillna(m["away_id"])
    m["label"] = [f"{lg} · {pd.Timestamp(k):%a %d %b %H:%M} UTC · {h} vs {a}"
                  for lg, k, h, a in zip(m["league"], m["kickoff_utc"], m["home"], m["away"],
                                         strict=True)]
    return m.drop(columns=["home_id", "away_id"])


@dataclass
class BetContext:
    """What the My bets page needs from the read-only database for the logged bets' matches."""

    matches: pd.DataFrame  # id, league, kickoff_utc, status, home_goals, away_goals, home, away
    predictions: pd.DataFrame  # id, match_id, created_at, p_final_h/d/a
    snapshots: pd.DataFrame  # sharp snapshots (Pinnacle, Kalshi) of those matches
    sharp: str = "pinnacle"


def load_bet_context(engine: Engine, match_ids: list[int] | tuple,
                     root: Path = REPO_ROOT) -> BetContext:
    sharp, _ = load_books(root)
    ids = sorted({int(i) for i in match_ids})
    with engine.connect() as conn:
        names = dict(conn.execute(select(Team.id, Team.name)).all())
        m = _frame(conn, select(Match.id, Match.league, Match.kickoff_utc, Match.status,
                                Match.home_goals, Match.away_goals, Match.home_id,
                                Match.away_id).where(Match.id.in_(ids)))
        preds = _frame(conn, select(Prediction.id, Prediction.match_id, Prediction.created_at,
                                    Prediction.p_final_h, Prediction.p_final_d,
                                    Prediction.p_final_a).where(Prediction.match_id.in_(ids)))
        snaps = _frame(conn, select(
            OddsSnapshot.match_id, OddsSnapshot.source, OddsSnapshot.bookmaker,
            OddsSnapshot.kind, OddsSnapshot.taken_at, OddsSnapshot.home, OddsSnapshot.draw,
            OddsSnapshot.away, OddsSnapshot.spread_home, OddsSnapshot.spread_draw,
            OddsSnapshot.spread_away).where(
            OddsSnapshot.match_id.in_(ids),
            ((OddsSnapshot.source == "odds_api") & (OddsSnapshot.bookmaker == sharp))
            | (OddsSnapshot.source == "kalshi")))
    if not m.empty:
        m["home"] = m["home_id"].map(names).fillna(m["home_id"])
        m["away"] = m["away_id"].map(names).fillna(m["away_id"])
    return BetContext(m, preds, snaps, sharp)


def evaluate_bets(bets: pd.DataFrame, ctx: BetContext, now: datetime,
                  method: str) -> pd.DataFrame:
    """The logged bets (id, match_id, outcome, bookmaker, price, stake, placed_at) with match,
    league, pick, fair_p, edge, close_p, clv, result and profit added (pricing/my_bets.py)."""
    cols = ["fair_p", "fair_at", "edge", "close_p", "close_source", "clv", "result", "profit"]
    out = bets.copy()
    if out.empty:
        for c in (*cols, "league", "kickoff_utc", "match", "pick", "status"):
            out[c] = pd.Series(dtype=object)
        return out
    matches = ctx.matches.set_index("id")
    rows = []
    for b in out.itertuples(index=False):
        if b.match_id not in matches.index:  # cannot happen with the foreign key; be safe
            rows.append(dict.fromkeys(cols))
            continue
        m = matches.loc[b.match_id]
        preds = ctx.predictions[ctx.predictions["match_id"] == b.match_id]
        snaps = ctx.snapshots[ctx.snapshots["match_id"] == b.match_id]
        v = my_bets.evaluate(b.outcome, float(b.price), float(b.stake), b.placed_at, m.to_dict(),
                     preds, snaps, now, ctx.sharp, method)
        rows.append({c: getattr(v, c) for c in cols})
    ev = pd.DataFrame(rows, columns=cols, index=out.index)
    out = pd.concat([out, ev], axis=1)
    info = out["match_id"].map(lambda i: matches.loc[i] if i in matches.index else None)
    out["league"] = [r["league"] if r is not None else "?" for r in info]
    out["kickoff_utc"] = [r["kickoff_utc"] if r is not None else pd.NaT for r in info]
    out["status"] = [r["status"] if r is not None else None for r in info]
    out["match"] = [f"{r['home']} vs {r['away']}" if r is not None else "?" for r in info]
    out["pick"] = [("Draw" if o == "D" else f"{r['home' if o == 'H' else 'away']} to win")
                   if r is not None else o for o, r in zip(out["outcome"], info, strict=True)]
    return out
