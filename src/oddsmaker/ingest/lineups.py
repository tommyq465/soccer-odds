"""Confirmed lineups from ESPN match summaries -> lineups (append-only).

Run: python -m oddsmaker.ingest.lineups [--hours-ahead 1.5] [--leagues EPL ..] [--dry-run]

- Candidates: our scheduled matches kicking off within --hours-ahead (lineups are announced about
  60-75 min before kickoff). Run it on the same cron as the pre-close odds pull.
- ESPN event ids come from the scoreboard (same parsing as ingest.fixtures); then one
  /summary?event={id} call per candidate (cached 10 min). The API is undocumented: any schema
  surprise skips that match with a warning instead of failing the run.
- A team's lineup counts as confirmed only when its roster has exactly 11 starters. Before that,
  nothing is stored.
- Stored: every roster player (starters and bench) with position, starter flag and formation.
  A new snapshot (new taken_at) is written only when the starter/bench split differs from the
  last stored snapshot for that match and team, so re-running is idempotent.
"""

from __future__ import annotations

import argparse
import logging
from collections import Counter
from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from oddsmaker.config import LEAGUES
from oddsmaker.db.append_only import insert_lineups
from oddsmaker.db.models import Lineup, Match
from oddsmaker.ingest.api import ApiError
from oddsmaker.ingest.common import PRICEABLE_STATUS
from oddsmaker.ingest.fixtures import ESPN_SOURCE, US_EASTERN, espn_client, fetch_espn, parse_espn
from oddsmaker.teams import TeamResolver

log = logging.getLogger(__name__)

SOURCE = ESPN_SOURCE
STARTERS = 11


def candidate_matches(session: Session, leagues: list[str], now: datetime,
                      hours_ahead: float) -> list[Match]:
    q = select(Match).where(Match.league.in_(leagues), Match.status == PRICEABLE_STATUS,
                            Match.kickoff_utc > now,
                            Match.kickoff_utc <= now + timedelta(hours=hours_ahead))
    return list(session.scalars(q.order_by(Match.kickoff_utc)))


def parse_rosters(summary: dict, league: str, resolver: TeamResolver) -> dict[str, dict]:
    """team_id -> {formation, players: [{player, player_ref, position, starter}]}.

    Only teams with exactly 11 starters (a confirmed lineup) are returned.
    """
    out = {}
    for roster in summary.get("rosters", []) or []:
        try:
            team_id = resolver.resolve(SOURCE, roster["team"]["displayName"], league)
            players = [{
                "player": p["athlete"]["displayName"],
                "player_ref": str(p["athlete"]["id"]),
                "position": (p.get("position") or {}).get("abbreviation"),
                "starter": bool(p.get("starter")),
            } for p in roster.get("roster", []) or []]
        except (KeyError, TypeError) as exc:
            log.warning("ESPN roster: unexpected schema (%s); skipped", exc)
            continue
        n_start = sum(p["starter"] for p in players)
        if team_id is None or n_start != STARTERS:
            if team_id and players:
                log.info("%s: %d starters listed; lineup not confirmed yet", team_id, n_start)
            continue
        out[team_id] = {"formation": roster.get("formation"), "players": players}
    return out


def latest_lineup(session: Session, match_id: int, team_id: str) -> set[tuple[str, bool]]:
    last = session.execute(select(Lineup.taken_at).where(
        Lineup.match_id == match_id, Lineup.team_id == team_id, Lineup.source == SOURCE)
        .order_by(Lineup.taken_at.desc()).limit(1)).scalar()
    if last is None:
        return set()
    q = select(Lineup.player_ref, Lineup.starter).where(
        Lineup.match_id == match_id, Lineup.team_id == team_id, Lineup.source == SOURCE,
        Lineup.taken_at == last)
    return {(r, bool(s)) for r, s in session.execute(q)}


def ingest(hours_ahead: float = 1.5, leagues: list[str] | None = None, dry_run: bool = False,
           engine=None, now: datetime | None = None) -> dict:
    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine, session_scope

    leagues = leagues or list(LEAGUES)
    now = now or datetime.now(UTC)
    resolver = TeamResolver.from_config()
    client = espn_client()
    engine = engine or get_engine()
    create_all(engine)
    stats = Counter()
    with session_scope(engine) as s:
        matches = candidate_matches(s, leagues, now, hours_ahead)
        stats["candidates"] = len(matches)
        for lg in sorted({m.league for m in matches}):
            lg_matches = [m for m in matches if m.league == lg]
            days = sorted({m.kickoff_utc.astimezone(US_EASTERN).date() for m in lg_matches})
            espn = {(e["home_id"], e["away_id"]): e["espn_id"]
                    for e in parse_espn(fetch_espn(client, lg, days), lg, resolver)}
            for m in lg_matches:
                event_id = espn.get((m.home_id, m.away_id))
                if event_id is None:
                    stats["no_espn_event"] += 1
                    log.warning("no ESPN event for %s v %s", m.home_id, m.away_id)
                    continue
                try:
                    summary = client.get_json(f"/{LEAGUES[lg].espn}/summary",
                                              {"event": event_id}, max_age=timedelta(minutes=10))
                except ApiError as exc:
                    stats["summary_failed"] += 1
                    log.warning("ESPN summary %s failed: %s", event_id, exc)
                    continue
                for team_id, lineup in parse_rosters(summary, lg, resolver).items():
                    if team_id not in (m.home_id, m.away_id):
                        log.warning("ESPN roster team %s not in match %s; skipped", team_id, m.id)
                        continue
                    stats["confirmed"] += 1
                    current = {(p["player_ref"], p["starter"]) for p in lineup["players"]}
                    if current == latest_lineup(s, m.id, team_id):
                        stats["unchanged"] += 1
                        continue
                    rows = [{**p, "match_id": m.id, "team_id": team_id, "source": SOURCE,
                             "formation": lineup["formation"], "taken_at": now}
                            for p in lineup["players"]]
                    stats["rows"] += len(rows)
                    if not dry_run:
                        stats["inserted"] += insert_lineups(s, rows)
    totals = {**dict(stats), "espn_calls": client.network_calls}
    print(resolver.report_unmapped())
    print(f"{'[dry-run] ' if dry_run else ''}lineups ingest: {totals}")
    return totals


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Confirmed lineups from ESPN.")
    parser.add_argument("--hours-ahead", type=float, default=1.5)
    parser.add_argument("--leagues", nargs="*", default=list(LEAGUES), choices=list(LEAGUES))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ingest(args.hours_ahead, args.leagues, args.dry_run)


if __name__ == "__main__":
    main()
