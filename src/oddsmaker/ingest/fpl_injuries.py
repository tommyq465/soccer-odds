"""Premier League availability from the FPL API -> injuries (source: FPL bootstrap-static).

Run: python -m oddsmaker.ingest.fpl_injuries [--dry-run]

- One call to https://fantasy.premierleague.com/api/bootstrap-static/ (cached 1 h).
- FPL `status` codes -> our status:
    a (available)  -> available (stored only when the player's last stored record was not)
    d (doubtful)   -> doubtful  (chance_of_playing_next_round is 25/50/75)
    i (injured), s (suspended) -> out
    u / n (unavailable / not eligible) -> out, unless the news says the player has left the club
      or is on loan; those are not team news and are skipped.
- reason = FPL `news` text, plus the chance of playing when FPL gives one.
- match_id = the team's next scheduled match in our DB (NULL if none is loaded yet).
- confidence = 1.0 (structured feed from the league's own game, not text extraction).
  importance stays NULL (the Phase 5 team-news agent classifies it in its own records);
  applied = True (confidence 1.0 >= 0.7, so the record may be shown as fact). source = 'fpl'.
- Idempotent: a row is written only when (status, reason, match_id) differs from the player's last
  stored record, so the table is a change log.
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
DEPARTED = re.compile(r"\b(loan|transferred|joined|left the club|permanent|released)\b", re.I)


def make_client() -> ApiClient:
    return ApiClient(BASE_URL, SOURCE)


def map_player(p: dict) -> tuple[str, str] | None:
    """(status, reason) for an FPL element, or None when it is not team news."""
    status = STATUS.get(p.get("status"))
    if status is None:
        log.warning("unknown FPL status %r for %s", p.get("status"), p.get("web_name"))
        return None
    news = (p.get("news") or "").strip()
    if p.get("status") in ("u", "n") and DEPARTED.search(news):
        return None
    chance = p.get("chance_of_playing_next_round")
    reason = news
    if status != "available" and chance is not None:
        reason = f"{news} (chance of playing next round: {chance}%)".strip()
    return status, reason or None


def player_name(p: dict) -> str:
    full = f"{p.get('first_name', '')} {p.get('second_name', '')}".strip()
    return full or p.get("web_name", "")


def next_matches(session: Session, now: datetime) -> dict[str, int]:
    q = (select(Match).where(Match.league == LEAGUE, Match.status == PRICEABLE_STATUS,
                             Match.kickoff_utc > now).order_by(Match.kickoff_utc))
    out: dict[str, int] = {}
    for m in session.scalars(q):
        out.setdefault(m.home_id, m.id)
        out.setdefault(m.away_id, m.id)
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
        new = []
        for p in data.get("elements", []):
            team_id = teams.get(p.get("team"))
            mapped = map_player(p)
            if team_id is None or mapped is None:
                stats["skipped"] += 1
                continue
            status, reason = mapped
            name = player_name(p)
            prev = latest.get((team_id, name))
            if status == "available" and (prev is None or prev.status == "available"):
                continue  # only record a return from injury
            match_id = upcoming.get(team_id)
            if prev and (prev.status, prev.reason, prev.match_id) == (status, reason, match_id):
                stats["unchanged"] += 1
                continue
            stats[status] += 1
            new.append(Injury(match_id=match_id, team_id=team_id, player=name, status=status,
                              reason=reason, importance=None, source_url=SOURCE_URL,
                              confidence=1.0, applied=True, taken_at=now,
                              source=SOURCE))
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
