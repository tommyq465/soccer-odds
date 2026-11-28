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

OUTCOMES = ("H", "D", "A")
SIDES = ("home", "draw", "away")
FREEZE = datetime(2026, 11, 16, tzinfo=UTC)  # pricing rules frozen; live results count from here
HORIZON_DAYS = 10  # matches shown: kickoffs in the next 10 days (the pricing job's window)
# Team-news and ESPN rows are written only when something changes and never say "back fit" when
# a player simply drops out of the news, so older rows are not shown as current. FPL writes an
# 'available' row when a player returns, so its rows need no cut-off.
NEWS_LOOKBACK = timedelta(days=10)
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


def load_board(engine: Engine, now: datetime | None = None, days: int = HORIZON_DAYS,
               root: Path = REPO_ROOT) -> Board:
    now = now or datetime.now(UTC)
    sharp, books = load_books(root)
    with engine.connect() as conn:
        names = dict(conn.execute(select(Team.id, Team.name)).all())
        m = _frame(conn, select(Match.id, Match.league, Match.kickoff_utc, Match.home_id,
                                Match.away_id).where(
            Match.status == "scheduled", Match.kickoff_utc > now,
            Match.kickoff_utc <= now + timedelta(days=days)).order_by(Match.kickoff_utc))
        ids = [int(i) for i in m["id"]] if not m.empty else []
        teams = sorted(set(m["home_id"]) | set(m["away_id"])) if ids else []
        preds = _frame(conn, select(Prediction.__table__).where(
            Prediction.match_id.in_(ids), Prediction.created_at <= now))
        snaps = _frame(conn, select(
            OddsSnapshot.match_id, OddsSnapshot.source, OddsSnapshot.bookmaker,
            OddsSnapshot.taken_at, OddsSnapshot.home, OddsSnapshot.draw, OddsSnapshot.away,
            OddsSnapshot.spread_home, OddsSnapshot.spread_draw, OddsSnapshot.spread_away).where(
            OddsSnapshot.match_id.in_(ids), OddsSnapshot.source.in_(("odds_api", "kalshi")),
            OddsSnapshot.kind.in_(("opening", "pre_close")), OddsSnapshot.taken_at <= now))
        holds = _frame(conn, select(NewsHold.__table__).where(NewsHold.match_id.in_(ids)))
        inj = _frame(conn, select(Injury.__table__).where(
            Injury.team_id.in_(teams), Injury.taken_at <= now).order_by(Injury.taken_at,
                                                                        Injury.id))
        latest = (preds.sort_values(["created_at", "id"]).groupby("match_id").tail(1)
                  .set_index("match_id")) if not preds.empty else preds
        latest_ids = [int(i) for i in latest["id"]] if not latest.empty else []
        picks = _frame(conn, select(Pick.__table__).where(Pick.prediction_id.in_(latest_ids)))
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
    return Board(now, m, preds, latest, snaps, picks, holds, inj, books, sharp, names)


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


def load_track_record(engine: Engine, since: datetime = FREEZE) -> TrackRecord:
    with engine.connect() as conn:
        names = dict(conn.execute(select(Team.id, Team.name)).all())
        q = (select(Pick.id, Pick.outcome, Pick.bookmaker, Pick.price, Pick.ev, Pick.stake_frac,
                    Pick.closing_price, Pick.clv, Pick.result, Prediction.match_id,
                    Prediction.created_at, Match.league, Match.kickoff_utc, Match.home_id,
                    Match.away_id, Match.home_goals, Match.away_goals)
             .join(Prediction, Pick.prediction_id == Prediction.id)
             .join(Match, Match.id == Prediction.match_id)
             .where(Prediction.created_at >= since))
        picks = _frame(conn, q)
        fm = _frame(conn, select(Match.id, Match.kickoff_utc, Match.home_goals,
                                 Match.away_goals).where(
            Match.status == "finished", Match.kickoff_utc >= since,
            Match.home_goals.is_not(None)))
        fp = _frame(conn, select(Prediction.match_id, Prediction.created_at, Prediction.id,
                                 Prediction.p_final_h, Prediction.p_final_d,
                                 Prediction.p_final_a).where(
            Prediction.match_id.in_([int(i) for i in fm["id"]] if not fm.empty else [])))
    if not picks.empty:
        # the earliest pick of each match + outcome (later ticks repeat the same bet)
        picks = (picks.sort_values(["created_at", "id"])
                 .groupby(["match_id", "outcome"]).head(1).reset_index(drop=True))
        picks["home"] = picks["home_id"].map(names).fillna(picks["home_id"])
        picks["away"] = picks["away_id"].map(names).fillna(picks["away_id"])
        picks["match"] = picks["home"] + " vs " + picks["away"]
        picks["pick"] = np.where(picks["outcome"] == "D", "Draw",
                                 np.where(picks["outcome"] == "H", picks["home"],
                                          picks["away"]) + " to win")
        picks["p_fair"] = (picks["ev"] + 1) / picks["price"]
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
        fair_matches=n_fair)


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
