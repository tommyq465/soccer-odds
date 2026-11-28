"""Cheap go / no-go checks for the scheduled workflows (read-only).

Run: python -m oddsmaker.jobs.gate tick|early|settle [--now 2026-11-28T13:07:00+00:00]

Prints the decision and, on GitHub Actions, writes ``go=true|false`` and ``leagues=EPL BUN``
to $GITHUB_OUTPUT so the workflow skips the full install and the jobs when there is nothing to
do. Imports only SQLAlchemy and the config (no pandas), so the gate step needs a ~15 s install
and the whole run is billed as one minute.

- tick (every 30 min, at :07 and :37): go for each league with a scheduled kickoff 45-75 min
  after the tick's slot time (the :07 / :37 it was scheduled for, so a run GitHub starts late
  still makes the slot's decision), unless the league already had an Odds API pull for that
  window (since kickoff - 80 min; a re-run never buys the same window twice). Catch-up: if a
  run was dropped, a kickoff 20-45 min away whose window was never pulled also counts.
- early (every 6 h): go for each league with a scheduled kickoff in the next 72 h that has no
  Odds API snapshot, unless the league had a pull in the last 24 h (the same rule as
  ingest/odds_api.py mode early, which makes the final decision with the event list).
- settle (each morning): go the morning after a round, i.e. when matches kicked off since the
  last settle run and nothing kicks off in the next 18 h; or when finished picks have waited
  more than 3 days (fixture-congested weeks without a gap).
"""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, exists, func, select
from sqlalchemy.orm import Session

from oddsmaker.config import LEAGUES, require_production_db
from oddsmaker.db.models import Match, OddsApiUsage, OddsSnapshot, Pick, Prediction
from oddsmaker.db.state import DbState

SCHEDULED = "scheduled"
TICK_MINUTES, TICK_OFFSET = 30, 7  # cron "7,37 * * * *"
BAND_FROM, BAND_TO = timedelta(minutes=45), timedelta(minutes=75)
CATCH_UP_FROM = timedelta(minutes=20)
WINDOW_PULLED = timedelta(minutes=80)  # a pull after kickoff - 80 min covers the window
EARLY_LOOKAHEAD, EARLY_DEDUP = timedelta(hours=72), timedelta(hours=24)
SETTLE_QUIET = timedelta(hours=18)
SETTLE_MAX_WAIT = timedelta(days=3)
SETTLE_AFTER_KICKOFF = timedelta(hours=2, minutes=30)


def tick_slot(now: datetime) -> datetime:
    """The latest :07 / :37 at or before ``now`` (the time the cron run was scheduled for)."""
    minute = now.minute - TICK_OFFSET
    back = minute % TICK_MINUTES
    return (now - timedelta(minutes=back)).replace(second=0, microsecond=0)


def last_league_pull(s: Session, league: str) -> datetime | None:
    """The later of the last paid Odds API call for the league and its newest snapshot."""
    sport = LEAGUES[league].odds_api
    a = s.execute(select(func.max(OddsApiUsage.ts)).where(
        OddsApiUsage.endpoint == "odds", OddsApiUsage.sport == sport)).scalar()
    b = s.execute(select(func.max(OddsSnapshot.taken_at))
                  .join(Match, Match.id == OddsSnapshot.match_id)
                  .where(Match.league == league, OddsSnapshot.source == "odds_api")).scalar()
    times = [_utc(t) for t in (a, b) if t is not None]
    return max(times) if times else None


def _utc(t: datetime) -> datetime:
    return t if t.tzinfo else t.replace(tzinfo=UTC)


def tick(engine: Engine, now: datetime) -> tuple[list[str], str]:
    slot = tick_slot(now)
    leagues, notes = [], []
    with Session(engine) as s:
        q = select(Match.league, Match.kickoff_utc).where(
            Match.status == SCHEDULED, Match.kickoff_utc > now + CATCH_UP_FROM,
            Match.kickoff_utc <= slot + BAND_TO)
        by_league: dict[str, list[datetime]] = {}
        for lg, ko in s.execute(q):
            by_league.setdefault(lg, []).append(_utc(ko))
        for lg, kos in sorted(by_league.items()):
            last = last_league_pull(s, lg)
            todo = [ko for ko in sorted(set(kos))
                    if last is None or last < ko - WINDOW_PULLED]
            if not todo:
                notes.append(f"{lg}: window already pulled at {last:%H:%M}")
                continue
            ko = todo[0]
            leagues.append(lg)
            if ko - slot >= BAND_FROM:
                notes.append(f"{lg}: kickoff {ko:%H:%M} UTC in the 45-75 min band")
            else:
                notes.append(f"{lg}: catch-up, kickoff {ko:%H:%M} UTC never pulled")
    return leagues, f"slot {slot:%H:%M} UTC; " + ("; ".join(notes) or "no kickoff 45-75 min away")


def early(engine: Engine, now: datetime) -> tuple[list[str], str]:
    leagues, notes = [], []
    with Session(engine) as s:
        unpriced = ~exists().where(OddsSnapshot.match_id == Match.id,
                                   OddsSnapshot.source == "odds_api")
        q = select(Match.league, func.min(Match.kickoff_utc)).where(
            Match.status == SCHEDULED, Match.kickoff_utc > now,
            Match.kickoff_utc <= now + EARLY_LOOKAHEAD, unpriced).group_by(Match.league)
        for lg, ko in s.execute(q):
            last = last_league_pull(s, lg)
            if last is not None and now - last < EARLY_DEDUP:
                notes.append(f"{lg}: pulled {last:%Y-%m-%d %H:%M}, under 24 h ago")
                continue
            leagues.append(lg)
            notes.append(f"{lg}: first unpriced kickoff {_utc(ko):%Y-%m-%d %H:%M} UTC")
    return sorted(leagues), "; ".join(notes) or "no unpriced kickoff in the next 72 h"


def settle(engine: Engine, now: datetime) -> tuple[list[str], str]:
    state = DbState(engine)
    last_run = state.get("last_run:settle")
    since = datetime.fromisoformat(last_run) if last_run else now - timedelta(days=7)
    with Session(engine) as s:
        # Matches that became settleable since the last run: kicked off more than 2.5 h before
        # now, and not yet 2.5 h old at the last run (so none falls between two runs).
        played = s.execute(select(func.count()).select_from(Match).where(
            Match.kickoff_utc > since - SETTLE_AFTER_KICKOFF,
            Match.kickoff_utc <= now - SETTLE_AFTER_KICKOFF)).scalar()
        upcoming = s.execute(select(func.count()).select_from(Match).where(
            Match.status == SCHEDULED, Match.kickoff_utc > now,
            Match.kickoff_utc <= now + SETTLE_QUIET)).scalar()
        waiting = s.execute(select(func.min(Match.kickoff_utc))
                            .select_from(Pick).join(Prediction,
                                                    Prediction.id == Pick.prediction_id)
                            .join(Match, Match.id == Prediction.match_id)
                            .where(Pick.result.is_(None),
                                   Match.kickoff_utc <= now - SETTLE_AFTER_KICKOFF)).scalar()
    if played and not upcoming:
        return ["ALL"], f"{played} match(es) since the last settle and none in the next 18 h"
    if waiting is not None and now - _utc(waiting) > SETTLE_MAX_WAIT:
        return ["ALL"], f"unsettled picks since {_utc(waiting):%Y-%m-%d}"
    return [], (f"{played} played since the last settle, {upcoming} in the next 18 h: "
                "round not over")


GATES = {"tick": tick, "early": early, "settle": settle}


def main(argv: list[str] | None = None) -> int:
    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine

    parser = argparse.ArgumentParser(description="Go / no-go for a scheduled workflow.")
    parser.add_argument("gate", choices=sorted(GATES))
    parser.add_argument("--now", help="ISO time (testing); default: now")
    args = parser.parse_args(argv)
    now = datetime.fromisoformat(args.now) if args.now else datetime.now(UTC)
    require_production_db()
    engine = get_engine()
    create_all(engine)
    leagues, why = GATES[args.gate](engine, now)
    go = bool(leagues)
    print(f"gate {args.gate}: {'GO' if go else 'skip'} ({why})")
    out = os.environ.get("GITHUB_OUTPUT")
    if out:
        with open(out, "a", encoding="utf-8") as f:
            f.write(f"go={'true' if go else 'false'}\n")
            f.write(f"leagues={' '.join(x for x in leagues if x != 'ALL')}\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
