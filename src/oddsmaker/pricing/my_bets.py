"""The owner's own bets (the site's "My bets" page): fair odds and edge when placed, closing
fair price and CLV, result and profit, and the summary. Deterministic; nothing here is stored.

Same rules as the value-bet pipeline, without importing it (the site must not load the model
stack; tests check the shared constants stay equal):
- fair odds when placed: the match's latest prediction created at or before the bet
  (``p_final``); none for a bet placed at or after kickoff (our prices are pre-match).
- closing line (jobs/settle.py): the last sharp snapshot before kickoff, within 3 h of it and
  taken after the bet was placed: Pinnacle from The Odds API, else a Kalshi midpoint with every
  spread <= 6 cents, devigged with the configured method (Shin). A bet placed after that last
  pull has no closing line, so no CLV. Only once the match has kicked off.
- CLV = price * p_close - 1; edge = p_final * price - 1.
- result: 'win' / 'loss' from the 90-minute score, 'void' when the match is postponed or
  cancelled (books void those bets); profit stake*(price-1), -stake, 0.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta

import numpy as np
import pandas as pd

from oddsmaker.pricing.devig import devig
from oddsmaker.pricing.odds import american_to_decimal

OUTCOMES = ("H", "D", "A")
SIDES = {"H": "home", "D": "draw", "A": "away"}
VOID_STATUSES = ("cancelled", "postponed")  # = jobs/settle.VOID_STATUSES
CLOSING_WINDOW = timedelta(hours=3)  # = jobs/settle.CLOSING_WINDOW
MAX_KALSHI_SPREAD = 0.06  # = features/live.DECISION_MAX_SPREAD
SNAPSHOT_KINDS = ("opening", "pre_close")  # live pulls are stored as these (jobs/settle.py)
MAX_STAKE = 1_000_000.0


def parse_odds(text: str, fmt: str) -> float:
    """Decimal odds from what was typed: American ('+150', '-120', '150') or decimal ('2.5').
    Raises ValueError with a message fit to show."""
    s = (text or "").strip().replace(" ", "")
    if not s:
        raise ValueError("Enter the odds you got.")
    try:
        x = float(s)
    except ValueError:
        raise ValueError(f"'{text}' is not a number.") from None
    if not np.isfinite(x):
        raise ValueError(f"'{text}' is not a number.")
    if fmt == "American":
        if abs(x) < 100:
            raise ValueError("American odds are -100 or lower, or +100 or higher.")
        return round(float(american_to_decimal(x)), 6)
    if x <= 1:
        raise ValueError("Decimal odds must be above 1.00.")
    if x > 1000:
        raise ValueError("Decimal odds above 1000 are not accepted.")
    return round(x, 6)


def check_stake(stake: float) -> float:
    if stake is None or not np.isfinite(stake) or stake <= 0:
        raise ValueError("The stake must be above 0.")
    if stake > MAX_STAKE:
        raise ValueError("That stake is too large.")
    return round(float(stake), 2)


def result_of(outcome: str, status: str | None, home_goals, away_goals) -> str | None:
    """'win' | 'loss' | 'void', or None while the match is not finished."""
    if status in VOID_STATUSES:
        return "void"
    if status != "finished" or home_goals is None or away_goals is None \
            or pd.isna(home_goals) or pd.isna(away_goals):
        return None
    actual = "H" if home_goals > away_goals else "A" if home_goals < away_goals else "D"
    return "win" if outcome == actual else "loss"


def profit_of(result: str | None, stake: float, price: float) -> float | None:
    if result == "win":
        return round(stake * (price - 1.0), 2)
    if result == "loss":
        return -round(stake, 2)
    if result == "void":
        return 0.0
    return None


def fair_prob_at(preds: pd.DataFrame, outcome: str, placed_at: datetime,
                 kickoff: datetime) -> tuple[float, datetime] | None:
    """(p_final for ``outcome``, prediction time) of the latest prediction made at or before the
    bet; None for a bet placed at or after kickoff or before our first price. ``preds``: one
    match's predictions (created_at, p_final_h/d/a)."""
    if preds.empty or pd.Timestamp(placed_at) >= pd.Timestamp(kickoff):
        return None
    before = preds[preds["created_at"] <= pd.Timestamp(placed_at)]
    if before.empty:
        return None
    row = before.sort_values(["created_at", "id"] if "id" in before else "created_at").iloc[-1]
    return float(row[f"p_final_{outcome.lower()}"]), row["created_at"]


def closing_sharp(snaps: pd.DataFrame, kickoff: datetime, after: datetime, sharp_book: str,
                  method: str) -> tuple[str, np.ndarray, datetime] | None:
    """(source, devigged H/D/A probabilities, taken_at) of the closing sharp line taken after
    ``after`` (jobs/settle.closing_sharp on a DataFrame of one match's snapshots)."""
    if snaps.empty:
        return None
    kick = pd.Timestamp(kickoff)
    lo = max(pd.Timestamp(after), kick - CLOSING_WINDOW)
    s = snaps[snaps["kind"].isin(SNAPSHOT_KINDS) & (snaps["taken_at"] > lo)
              & (snaps["taken_at"] < kick)]
    s = s.dropna(subset=["home", "draw", "away"])
    for source, book, max_spread in (("odds_api", sharp_book, None),
                                     ("kalshi", "kalshi", MAX_KALSHI_SPREAD)):
        c = s[(s["source"] == source) & (s["bookmaker"] == book)]
        if max_spread is not None and not c.empty:
            spreads = c[["spread_home", "spread_draw", "spread_away"]].astype(float)
            c = c[spreads.notna().all(axis=1) & (spreads <= max_spread + 1e-9).all(axis=1)]
        if c.empty:
            continue
        row = c.sort_values("taken_at").iloc[-1]
        p = devig(np.array([[row["home"], row["draw"], row["away"]]], dtype=float), method)[0]
        return f"{source}:{book}", p, row["taken_at"]
    return None


@dataclass
class BetView:
    """One logged bet with everything worked out from the database."""

    fair_p: float | None  # our p_final for the pick when it was placed
    fair_at: datetime | None  # when that prediction was made
    edge: float | None  # fair_p * price - 1
    close_p: float | None  # devigged closing sharp probability for the pick
    close_source: str | None
    clv: float | None  # price * close_p - 1
    result: str | None  # win | loss | void | None (pending)
    profit: float | None


def evaluate(outcome: str, price: float, stake: float, placed_at: datetime, match: dict,
             preds: pd.DataFrame, snaps: pd.DataFrame, now: datetime, sharp_book: str,
             method: str) -> BetView:
    """``match``: kickoff_utc, status, home_goals, away_goals of the bet's match."""
    kickoff = match["kickoff_utc"]
    fair = fair_prob_at(preds, outcome, placed_at, kickoff)
    close = None
    result = result_of(outcome, match.get("status"), match.get("home_goals"),
                       match.get("away_goals"))
    if result != "void" and pd.Timestamp(now) >= pd.Timestamp(kickoff):
        close = closing_sharp(snaps, kickoff, placed_at, sharp_book, method)
    close_p = float(close[1][OUTCOMES.index(outcome)]) if close else None
    return BetView(
        fair_p=fair[0] if fair else None,
        fair_at=fair[1] if fair else None,
        edge=round(fair[0] * price - 1.0, 6) if fair else None,
        close_p=close_p,
        close_source=close[0] if close else None,
        clv=round(price * close_p - 1.0, 6) if close_p is not None else None,
        result=result,
        profit=profit_of(result, stake, price),
    )


# --- summary ---------------------------------------------------------------------------------

@dataclass
class Summary:
    bets: int
    wins: int
    losses: int
    voids: int
    pending: int
    staked: float  # every bet, pending included
    settled_staked: float  # wins and losses only: the ROI denominator
    profit: float  # settled bets
    roi: float | None  # profit / settled_staked
    clv_mean: float | None
    clv_n: int


def summarize(bets: pd.DataFrame) -> Summary:
    """``bets``: one row per bet with stake, result, profit, clv."""
    if bets.empty:
        return Summary(0, 0, 0, 0, 0, 0.0, 0.0, 0.0, None, None, 0)
    res = bets["result"]
    settled = bets[res.isin(("win", "loss"))]
    settled_staked = float(settled["stake"].sum())
    profit = float(bets["profit"].fillna(0).sum())
    clv = bets["clv"].dropna()
    return Summary(
        bets=len(bets), wins=int((res == "win").sum()), losses=int((res == "loss").sum()),
        voids=int((res == "void").sum()), pending=int(res.isna().sum()),
        staked=round(float(bets["stake"].sum()), 2), settled_staked=round(settled_staked, 2),
        profit=round(profit, 2),
        roi=profit / settled_staked if settled_staked > 0 else None,
        clv_mean=float(clv.mean()) if len(clv) else None, clv_n=len(clv),
    )


def breakdown(bets: pd.DataFrame, by: str) -> pd.DataFrame:
    """One row per value of ``by`` (e.g. bookmaker, league), largest first: bets, wins, losses,
    voids, pending, staked, profit, roi, clv_mean, clv_n."""
    cols = ["key", "bets", "wins", "losses", "voids", "pending", "staked", "profit", "roi",
            "clv_mean", "clv_n"]
    if bets.empty:
        return pd.DataFrame(columns=cols)
    rows = []
    for key, g in bets.groupby(by, sort=False):
        s = summarize(g)
        rows.append({"key": key, "bets": s.bets, "wins": s.wins, "losses": s.losses,
                     "voids": s.voids, "pending": s.pending, "staked": s.staked,
                     "profit": s.profit, "roi": s.roi, "clv_mean": s.clv_mean,
                     "clv_n": s.clv_n})
    return pd.DataFrame(rows, columns=cols).sort_values(["bets", "key"],
                                                        ascending=[False, True],
                                                        ignore_index=True)
