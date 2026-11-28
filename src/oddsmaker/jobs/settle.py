"""Settle picks and compute CLV for finished matches.

Run: python -m oddsmaker.jobs.settle [--dry-run]

For every pick whose match is over:
- result: 'win' / 'loss' from the final score (90 minutes, the 1X2 the books settle);
  'void' when the match was cancelled or postponed (books void those bets; a rescheduled match
  is priced again as new predictions).
- closing line (docs/TODO.md): the last snapshot taken before kickoff, within 3 h of it, AND
  after the pick's prediction was created (otherwise a pick made after the final pull would get
  zero CLV by construction; and a days-old price left by a missed pre-close pull is not a
  closing line).
  Live snapshots are stored as opening / pre_close; the closing line is picked
  here by time, never by relabelling a row (odds_snapshots is append-only).
- clv = price * p_close - 1, where p_close is the closing sharp price devigged the same way as
  pricing (config/pricing.yaml devig, Shin): Pinnacle, else a Kalshi midpoint with every spread
  <= 6 cents. Same definition as the backtest (backtest/pricing_backtest.add_clv).
- closing_price: the same book's last price before kickoff (after the prediction), for
  "beat the closing price" stats. Either may stay NULL when no snapshot qualifies.
Picks are not append-only; only result / closing_price / clv are written, and only when they
change, so re-running is a no-op. Matches still scheduled or live are left alone.
"""

from __future__ import annotations

import argparse
import logging
from collections import Counter
from datetime import UTC, datetime, timedelta

import numpy as np
from sqlalchemy import select
from sqlalchemy.orm import Session

from oddsmaker.db.models import Match, OddsSnapshot, Pick, Prediction
from oddsmaker.features.live import DECISION_MAX_SPREAD
from oddsmaker.ingest.odds_api import load_bookmakers
from oddsmaker.pricing.devig import devig
from oddsmaker.pricing.params import load_pricing_params

log = logging.getLogger(__name__)

VOID_STATUSES = ("cancelled", "postponed")
CLOSING_WINDOW = timedelta(hours=3)  # the pre-close pull is ~1 h before kickoff
OUTCOME_COL = {"H": "home", "D": "draw", "A": "away"}


def result_of(pick: Pick, m: Match) -> str | None:
    if m.status in VOID_STATUSES:
        return "void"
    if m.status != "finished" or m.home_goals is None or m.away_goals is None:
        return None
    actual = "H" if m.home_goals > m.away_goals else "A" if m.home_goals < m.away_goals else "D"
    return "win" if pick.outcome == actual else "loss"


def _last_snapshot(session: Session, match: Match, after: datetime, source: str,
                   bookmaker: str, kalshi_spread: float | None = None) -> OddsSnapshot | None:
    q = (select(OddsSnapshot).where(
        OddsSnapshot.match_id == match.id, OddsSnapshot.source == source,
        OddsSnapshot.bookmaker == bookmaker, OddsSnapshot.kind.in_(("opening", "pre_close")),
        OddsSnapshot.taken_at > max(after, match.kickoff_utc - CLOSING_WINDOW),
        OddsSnapshot.taken_at < match.kickoff_utc)
         .order_by(OddsSnapshot.taken_at.desc()))
    for snap in session.scalars(q):
        if None in (snap.home, snap.draw, snap.away):
            continue
        if kalshi_spread is not None:
            spreads = (snap.spread_home, snap.spread_draw, snap.spread_away)
            if any(s is None or s > kalshi_spread + 1e-9 for s in spreads):
                continue
        return snap
    return None


def closing_sharp(session: Session, match: Match, after: datetime, sharp_book: str,
                  method: str) -> tuple[str, tuple[float, float, float]] | None:
    """(source, devigged probabilities) of the closing sharp line after ``after``."""
    for source, book, spread in (("odds_api", sharp_book, None),
                                 ("kalshi", "kalshi", DECISION_MAX_SPREAD)):
        snap = _last_snapshot(session, match, after, source, book, spread)
        if snap is not None:
            p = devig(np.array([[snap.home, snap.draw, snap.away]], dtype=float), method)[0]
            return f"{source}:{book}", (float(p[0]), float(p[1]), float(p[2]))
    return None


def settle(session: Session, now: datetime, sharp_book: str, method: str,
           dry_run: bool = False) -> Counter:
    stats = Counter()
    q = (select(Pick, Prediction, Match)
         .join(Prediction, Prediction.id == Pick.prediction_id)
         .join(Match, Match.id == Prediction.match_id)
         .where(Match.kickoff_utc < now))
    for pick, pred, m in session.execute(q).all():
        result = result_of(pick, m)
        if result is None:
            stats["not_finished"] += 1
            continue
        clv = closing_price = None
        if result != "void":
            sharp = closing_sharp(session, m, pred.created_at, sharp_book, method)
            if sharp is not None:
                p_close = sharp[1]["HDA".index(pick.outcome)]
                clv = round(pick.price * p_close - 1.0, 6)
            own = _last_snapshot(session, m, pred.created_at, "odds_api", pick.bookmaker)
            if own is not None:
                closing_price = float(getattr(own, OUTCOME_COL[pick.outcome]))
        new = (result, closing_price, clv)
        if (pick.result, pick.closing_price, pick.clv) == new:
            stats["unchanged"] += 1
            continue
        stats[f"settled_{result}"] += 1
        stats["with_clv"] += clv is not None
        if not dry_run:
            pick.result, pick.closing_price, pick.clv = new
    if not dry_run:
        session.flush()
    return stats


def run(dry_run: bool = False, engine=None, now: datetime | None = None) -> dict:
    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine, session_scope

    now = now or datetime.now(UTC)
    engine = engine or get_engine()
    create_all(engine)
    params = load_pricing_params()
    with session_scope(engine) as s:
        stats = settle(s, now, load_bookmakers().sharp, params.devig, dry_run)
        if dry_run:
            s.rollback()
    out = dict(stats)
    print(f"{'[dry-run] ' if dry_run else ''}settle: {out}")
    return out


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Settle picks and compute CLV.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    run(args.dry_run)


if __name__ == "__main__":
    main()
