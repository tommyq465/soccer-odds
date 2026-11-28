"""Premier League availability from the FPL API -> injuries (source: FPL bootstrap-static).

Run: python -m oddsmaker.ingest.fpl_injuries [--dry-run]

- One call to https://fantasy.premierleague.com/api/bootstrap-static/ (cached 1 h).
- Status, decided by code for the player's next match (owner rule, 2026-11-28; the LLM never
  relabels FPL data):
    out       FPL status i / s / u / n, or chance_of_playing_next_round == 0, or a return date
              ("Expected back 2 Dec", "Suspended until 5 Dec") after that match's kickoff date;
    doubtful  any other unavailable player (FPL d with a 25/50/75% chance);
    available FPL status a (stored only when the player's last stored record was not).
  Players whose news says they left the club (loan, transfer, "has departed", "has returned to
  <club>") are not team news and are skipped.
- reason = FPL `news` text, plus the chance of playing when FPL gives one.
- expected_return = the return date from the news ("2 Dec"), else NULL.
- importance (code, not LLM): key if the player started >= 60% of his team's league games this
  season (team games = the most starts by any of its players), rotation if >= 25%, else
  fringe. NULL when no team has started a game yet.
- match_id = the team's next scheduled match in our DB (NULL if none is loaded yet).
- confidence = 1.0 (structured feed from the league's own game, not text extraction);
  applied = True (may be shown as fact). source = 'fpl'.
- Idempotent: a row is written only when (status, reason, match_id, importance) differs from the
  player's last stored record, so the table is a change log.
"""

from __future__ import annotations

import argparse
import logging
import re
from collections import Counter
from datetime import UTC, datetime, timedelta

from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from oddsmaker.db.models import Injury, Match
from oddsmaker.ingest.api import ApiClient
from oddsmaker.ingest.common import PRICEABLE_STATUS
from oddsmaker.teams import TeamResolver, sync_teams

log = logging.getLogger(__name__)

SOURCE = "fpl"
LEAGUE = "EPL"
BASE_URL = "https://fantasy.premierleague.com/api"
SOURCE_URL = f"{BASE_URL}/bootstrap-static/"
STATUS = {"a": "available", "d": "doubtful", "i": "out", "s": "out", "u": "out", "n": "out"}
DEPARTED = re.compile(r"\b(loan|transferred|joined|left the club|permanent|released|"
                      r"departed|returned to)\b", re.I)
RETURN_DATE = re.compile(r"\b(?:expected back|suspended until)\s+(\d{1,2})\s+([A-Za-z]{3})",
                         re.I)
MONTHS = {m: i for i, m in enumerate(
    ("jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"), 1)}
KEY_SHARE, ROTATION_SHARE = 0.60, 0.25


def make_client() -> ApiClient:
    return ApiClient(BASE_URL, SOURCE)


def return_date(news: str, now: datetime):
    """The date in "Expected back 2 Dec" / "Suspended until 5 Dec" (year: the first such date
    not more than 60 days before ``now``), or None."""
    from datetime import date

    m = RETURN_DATE.search(news or "")
    if not m or m.group(2).lower() not in MONTHS:
        return None
    day, month = int(m.group(1)), MONTHS[m.group(2).lower()]
    for year in (now.year - 1, now.year, now.year + 1):
        try:
            d = date(year, month, day)
        except ValueError:
            return None
        if d >= now.date() - timedelta(days=60):
            return d
    return None


def map_player(p: dict, kickoff: datetime | None = None, now: datetime | None = None
               ) -> tuple[str, str | None, str | None] | None:
    """(status, reason, expected_return) for an FPL element and the player's next kickoff, or
    None when it is not team news."""
    status = STATUS.get(p.get("status"))
    if status is None:
        log.warning("unknown FPL status %r for %s", p.get("status"), p.get("web_name"))
        return None
    news = (p.get("news") or "").strip()
    if p.get("status") != "a" and DEPARTED.search(news):
        return None
    chance = p.get("chance_of_playing_next_round")
    back = return_date(news, now or datetime.now(UTC))
    if status != "available":
        if chance == 0 or (back is not None and kickoff is not None
                           and back > kickoff.date()):
            status = "out"
    reason = news
    if status != "available" and chance is not None:
        reason = f"{news} (chance of playing next round: {chance}%)".strip()
    expected = f"{back.day} {back:%b}" if back is not None else None
    return status, reason or None, expected


def importance(p: dict, team_games: int) -> str | None:
    if not team_games:
        return None
    share = (p.get("starts") or 0) / team_games
    return "key" if share >= KEY_SHARE else "rotation" if share >= ROTATION_SHARE else "fringe"


def player_name(p: dict) -> str:
    full = f"{p.get('first_name', '')} {p.get('second_name', '')}".strip()
    return full or p.get("web_name", "")


def next_matches(session: Session, now: datetime) -> dict[str, Match]:
    q = (select(Match).where(Match.league == LEAGUE, Match.status == PRICEABLE_STATUS,
                             Match.kickoff_utc > now).order_by(Match.kickoff_utc))
    out: dict[str, Match] = {}
    for m in session.scalars(q):
        out.setdefault(m.home_id, m)
        out.setdefault(m.away_id, m)
    return out


def latest_records(session: Session) -> dict[tuple[str, str], Injury]:
    """(team_id, player) -> most recent FPL-feed record (pre-Phase-5 rows have source NULL;
    team-news agent rows that cite the FPL URL have source 'team_news' and are excluded)."""
    q = (select(Injury).where(Injury.source_url == SOURCE_URL,
                              or_(Injury.source == SOURCE, Injury.source.is_(None)))
         .order_by(Injury.taken_at, Injury.id))
    return {(r.team_id, r.player): r for r in session.scalars(q)}


def ingest(dry_run: bool = False, engine=None, now: datetime | None = None) -> dict:
    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine, session_scope

    now = now or datetime.now(UTC)
    client, resolver = make_client(), TeamResolver.from_config()
    data = client.get_json("/bootstrap-static/", max_age=timedelta(hours=1))
    teams = {t["id"]: resolver.resolve(SOURCE, t["name"], LEAGUE) for t in data.get("teams", [])}
    print(resolver.report_unmapped())

    engine = engine or get_engine()
    create_all(engine)
    stats = Counter(players=len(data.get("elements", [])))
    with session_scope(engine) as s:
        if not dry_run:
            sync_teams(s)
        upcoming = next_matches(s, now)
        latest = latest_records(s)
        team_games: dict[int, int] = {}
        for p in data.get("elements", []):
            team_games[p.get("team")] = max(team_games.get(p.get("team"), 0),
                                            p.get("starts") or 0)
        new = []
        for p in data.get("elements", []):
            team_id = teams.get(p.get("team"))
            match = upcoming.get(team_id)
            mapped = map_player(p, match.kickoff_utc if match else None, now)
            name = player_name(p)
            prev = latest.get((team_id, name))
            if mapped is None and team_id is not None and prev is not None and (
                    p.get("status") != "a" and DEPARTED.search(p.get("news") or "")):
                # Left the club but already in the change log: one closing 'out' row (with
                # importance) so his last stored record is current; unchanged afterwards.
                news = (p.get("news") or "").strip()
                chance = p.get("chance_of_playing_next_round")
                mapped = ("out", f"{news} (chance of playing next round: {chance}%)"
                          if chance is not None else news or None, None)
            if team_id is None or mapped is None:
                stats["skipped"] += 1
                continue
            status, reason, expected = mapped
            if status == "available" and (prev is None or prev.status == "available"):
                continue  # only record a return from injury
            match_id = match.id if match else None
            imp = importance(p, team_games[p["team"]]) if status != "available" else None
            if prev and (prev.status, prev.reason, prev.match_id, prev.importance) == (
                    status, reason, match_id, imp):
                stats["unchanged"] += 1
                continue
            stats[status] += 1
            new.append(Injury(match_id=match_id, team_id=team_id, player=name, status=status,
                              reason=reason, importance=imp,
                              source_url=SOURCE_URL, confidence=1.0, applied=True,
                              taken_at=now, expected_return=expected, source=SOURCE))
        stats["new_records"] = len(new)
        if not dry_run:
            s.add_all(new)
    totals = {**dict(stats), "network_calls": client.network_calls}
    print(f"{'[dry-run] ' if dry_run else ''}fpl injuries: {totals}")
    return totals


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Premier League injuries from the FPL API.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ingest(args.dry_run)


if __name__ == "__main__":
    main()
