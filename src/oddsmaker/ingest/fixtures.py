"""Upcoming fixtures from football-data.org, cross-checked against ESPN's scoreboard -> matches.

Run: python -m oddsmaker.ingest.fixtures [--days 10] [--leagues EPL ..] [--no-espn] [--dry-run]

- football-data.org (v4, free tier, 10 calls/min) is the primary source: one call to
  /v4/matches for all five competitions covers the window (yesterday through today + --days).
  The client follows the X-Requests-Available-Minute / X-RequestCounter-Reset headers.
- ESPN's scoreboard (one call per league and US-Eastern date, cached 6 h) is the cross-check:
  kickoff differences over 10 minutes, missing games and status disagreements are logged.
- Postponements: football-data.org POSTPONED / SUSPENDED / CANCELLED map to our statuses of the
  same name. If ESPN says postponed or cancelled while football-data.org still has the match as
  scheduled, we store it as postponed (the conservative choice: it won't be priced). Matches we
  hold as scheduled inside the window that neither feed lists any more are logged for review.
- Upserts never clear stored scores or shots (`common.upsert_fixtures`). Re-running is a no-op.
"""

from __future__ import annotations

import argparse
import logging
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from zoneinfo import ZoneInfo

from sqlalchemy import func, select
from sqlalchemy.exc import SQLAlchemyError

from oddsmaker.config import LEAGUES, get_settings, season_code
from oddsmaker.db.models import Match
from oddsmaker.ingest.api import ApiClient, ApiError, RateLimitHeaders
from oddsmaker.ingest.common import upsert_fixtures
from oddsmaker.teams import TeamResolver, sync_teams

log = logging.getLogger(__name__)

FDORG_SOURCE, ESPN_SOURCE = "fdorg", "espn"
FDORG_BASE = "https://api.football-data.org/v4"
ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports/soccer"
FDORG_INTERVAL_S = 6.5  # 10 calls/min on the free tier, plus the header-driven throttle
KICKOFF_TOLERANCE = timedelta(minutes=10)
# How far back the window reaches for matches that kicked off but still have no result (Phase 8:
# matches outside yesterday..+days were never refreshed, e.g. after missed daily runs).
RESULTS_LOOKBACK_DAYS = 14
# ~30 scoreboard calls per full run (one per league and date); cache them 6 h so an hourly
# fixtures job refreshes ESPN about 4 times a day, not 24.
ESPN_MAX_AGE = timedelta(hours=6)
US_EASTERN = ZoneInfo("America/New_York")

FDORG_STATUS = {
    "SCHEDULED": "scheduled", "TIMED": "scheduled",
    "IN_PLAY": "live", "PAUSED": "live", "LIVE": "live",
    "FINISHED": "finished", "AWARDED": "finished",
    "POSTPONED": "postponed", "SUSPENDED": "suspended", "CANCELLED": "cancelled",
}
ESPN_POSTPONED = {"STATUS_POSTPONED": "postponed", "STATUS_CANCELED": "cancelled",
                  "STATUS_CANCELLED": "cancelled", "STATUS_SUSPENDED": "suspended",
                  "STATUS_ABANDONED": "suspended", "STATUS_DELAYED": "postponed"}


@dataclass
class Fixture:
    league: str
    season: str
    kickoff_utc: datetime
    home_id: str
    away_id: str
    status: str
    home_goals: int | None = None
    away_goals: int | None = None
    espn_id: str | None = None

    @property
    def key(self):
        return (self.league, self.season, self.home_id, self.away_id)

    def row(self) -> dict:
        return {"league": self.league, "season": self.season, "kickoff_utc": self.kickoff_utc,
                "home_id": self.home_id, "away_id": self.away_id, "status": self.status,
                "home_goals": self.home_goals, "away_goals": self.away_goals}


def parse_utc(s: str) -> datetime:
    return datetime.fromisoformat(s.replace("Z", "+00:00")).astimezone(UTC)


def fdorg_client() -> ApiClient:
    key = get_settings().football_data_org_key
    if not key:
        raise SystemExit("FOOTBALL_DATA_ORG_KEY is not set (.env or Actions secret)")
    return ApiClient(FDORG_BASE, FDORG_SOURCE, interval=FDORG_INTERVAL_S,
                     headers={"X-Auth-Token": key.get_secret_value()},
                     rate_limit=RateLimitHeaders())


def espn_client() -> ApiClient:
    return ApiClient(ESPN_BASE, ESPN_SOURCE)


# --- football-data.org -------------------------------------------------------------------------

FDORG_MAX_SPAN = timedelta(days=10)  # "Specified period must not exceed 10 days" (HTTP 400)


def date_chunks(date_from: date, date_to: date, span: timedelta = FDORG_MAX_SPAN):
    """Split the inclusive range [date_from, date_to] into football-data.org query ranges.

    Verified 2026-11-19: the API treats dateTo as exclusive (dateFrom=18, dateTo=28 returned
    matches through the 27th; dateFrom=dateTo returned none), and dateTo - dateFrom may be at
    most 10 days. Yields (dateFrom, dateTo_exclusive) pairs.
    """
    start, stop = date_from, date_to + timedelta(days=1)
    while start < stop:
        end = min(start + span, stop)
        yield start, end
        start = end


def fetch_fdorg(client: ApiClient, leagues: list[str], date_from: date, date_to: date) -> list:
    matches: dict[int, dict] = {}
    for lo, hi in date_chunks(date_from, date_to):
        params = {"competitions": ",".join(LEAGUES[lg].fdorg for lg in leagues),
                  "dateFrom": lo.isoformat(), "dateTo": hi.isoformat()}
        data = client.get_json("/matches", params, max_age=timedelta(minutes=30))
        for m in data.get("matches", []):
            matches[m["id"]] = m
    rl = client.rate_limit
    budget = (f"calls left this minute: {rl.last_remaining}, reset in {rl.last_reset}s"
              if rl and rl.last_remaining is not None else "served from cache")
    log.info("football-data.org: %d matches in %s..%s (%s)", len(matches), date_from, date_to,
             budget)
    return list(matches.values())


def parse_fdorg(raw: list[dict], resolver: TeamResolver) -> list[Fixture]:
    by_code = {lg.fdorg: lg.code for lg in LEAGUES.values()}
    out = []
    for m in raw:
        league = by_code.get(m.get("competition", {}).get("code"))
        if league is None:
            continue
        home = resolver.resolve(FDORG_SOURCE, m["homeTeam"].get("name") or "", league)
        away = resolver.resolve(FDORG_SOURCE, m["awayTeam"].get("name") or "", league)
        status = FDORG_STATUS.get(m.get("status"))
        if status is None:
            log.warning("unknown football-data.org status %r (match %s)", m.get("status"), m["id"])
            continue
        if not (home and away):
            continue
        start = (m.get("season") or {}).get("startDate")
        season = season_code(int(start[:4])) if start else None
        if season is None:
            log.warning("match %s has no season start date; skipped", m["id"])
            continue
        ft = (m.get("score") or {}).get("fullTime") or {}
        finished = status == "finished" and ft.get("home") is not None
        out.append(Fixture(league, season, parse_utc(m["utcDate"]), home, away, status,
                           ft.get("home") if finished else None,
                           ft.get("away") if finished else None))
    return out


# --- ESPN ---------------------------------------------------------------------------------------

def fetch_espn(client: ApiClient, league: str, days: list[date]) -> list[dict]:
    events: dict[str, dict] = {}
    for d in days:
        try:
            data = client.get_json(f"/{LEAGUES[league].espn}/scoreboard",
                                   {"dates": d.strftime("%Y%m%d")}, max_age=ESPN_MAX_AGE)
        except ApiError as exc:  # undocumented API: degrade to no cross-check
            log.warning("ESPN scoreboard unavailable for %s %s: %s", league, d, exc)
            continue
        for ev in data.get("events", []) or []:
            events[str(ev.get("id"))] = ev
    return list(events.values())


def parse_espn(events: list[dict], league: str, resolver: TeamResolver) -> list[dict]:
    """[{home_id, away_id, kickoff_utc, status_name, espn_id}] (defensive about schema drift)."""
    out = []
    for ev in events:
        try:
            comp = ev["competitions"][0]
            teams = {c["homeAway"]: c["team"]["displayName"] for c in comp["competitors"]}
            out.append({
                "home_id": resolver.resolve(ESPN_SOURCE, teams["home"], league),
                "away_id": resolver.resolve(ESPN_SOURCE, teams["away"], league),
                "kickoff_utc": parse_utc(ev["date"]),
                "status_name": ev.get("status", {}).get("type", {}).get("name", ""),
                "espn_id": str(ev["id"]),
            })
        except (KeyError, IndexError, TypeError, ValueError) as exc:
            log.warning("ESPN event %s: unexpected schema (%s); skipped", ev.get("id"), exc)
    return out


def cross_check(fixtures: list[Fixture], espn: list[dict], league: str) -> dict[str, int]:
    """Compare one league's fixtures with ESPN. Mutates status to postponed when ESPN says so."""
    stats = Counter()
    espn_by_pair = {(e["home_id"], e["away_id"]): e for e in espn if e["home_id"] and e["away_id"]}
    seen = set()
    for f in fixtures:
        if f.league != league:
            continue
        e = espn_by_pair.get((f.home_id, f.away_id))
        if e is None:
            stats["missing_in_espn"] += 1
            log.warning("cross-check: %s %s v %s (%s) not on ESPN's scoreboard",
                        league, f.home_id, f.away_id, f"{f.kickoff_utc:%Y-%m-%d %H:%M}")
            continue
        seen.add((f.home_id, f.away_id))
        f.espn_id = e["espn_id"]
        stats["matched"] += 1
        espn_status = ESPN_POSTPONED.get(e["status_name"])
        if espn_status and f.status == "scheduled":
            stats["postponed_by_espn"] += 1
            log.warning("cross-check: ESPN has %s v %s as %s, football-data.org as scheduled; "
                        "storing as postponed", f.home_id, f.away_id, e["status_name"])
            f.status = "postponed"
        if f.status == "scheduled" and abs(e["kickoff_utc"] - f.kickoff_utc) > KICKOFF_TOLERANCE:
            stats["kickoff_mismatch"] += 1
            log.warning("cross-check: kickoff differs for %s v %s: football-data.org %s, ESPN %s "
                        "(keeping football-data.org)", f.home_id, f.away_id,
                        f"{f.kickoff_utc:%Y-%m-%d %H:%M}", f"{e['kickoff_utc']:%Y-%m-%d %H:%M}")
    lo = min((f.kickoff_utc for f in fixtures if f.league == league), default=None)
    hi = max((f.kickoff_utc for f in fixtures if f.league == league), default=None)
    for pair, e in espn_by_pair.items():
        if pair not in seen and lo and lo <= e["kickoff_utc"] <= hi:
            stats["missing_in_fdorg"] += 1
            log.warning("cross-check: ESPN lists %s v %s (%s) but football-data.org does not",
                        *pair, f"{e['kickoff_utc']:%Y-%m-%d %H:%M}")
    return dict(stats)


def espn_days(fixtures: list[Fixture], league: str) -> list[date]:
    """ESPN's `dates` filter follows US Eastern dates; query each date our fixtures fall on."""
    return sorted({f.kickoff_utc.astimezone(US_EASTERN).date()
                   for f in fixtures if f.league == league})


# --- job ----------------------------------------------------------------------------------------

def stale_scheduled(session, fixtures: list[Fixture], start: datetime, end: datetime,
                    leagues: list[str]) -> list[Match]:
    """Matches we hold as scheduled inside the window that the feed no longer lists."""
    keys = {f.key for f in fixtures}
    q = select(Match).where(Match.status == "scheduled", Match.league.in_(leagues),
                            Match.kickoff_utc >= start, Match.kickoff_utc <= end)
    return [m for m in session.scalars(q)
            if (m.league, m.season, m.home_id, m.away_id) not in keys]


def oldest_unfinished(session, leagues: list[str], before: datetime,
                      lookback_days: int = RESULTS_LOOKBACK_DAYS) -> date | None:
    """Kickoff date of the oldest match still scheduled or live that kicked off before `before`
    (and within the lookback), so its result is fetched even if a daily run was missed."""
    q = select(func.min(Match.kickoff_utc)).where(
        Match.status.in_(("scheduled", "live")), Match.league.in_(leagues),
        Match.kickoff_utc < before, Match.kickoff_utc >= before - timedelta(days=lookback_days))
    oldest = session.scalar(q)
    if oldest is None:
        return None
    return (oldest if oldest.tzinfo else oldest.replace(tzinfo=UTC)).date()


def ingest(days: int = 10, leagues: list[str] | None = None, use_espn: bool = True,
           dry_run: bool = False, engine=None, now: datetime | None = None) -> dict:
    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine, session_scope

    leagues = leagues or list(LEAGUES)
    now = now or datetime.now(UTC)
    date_from, date_to = (now - timedelta(days=1)).date(), (now + timedelta(days=days)).date()
    espn_from = date_from
    oldest = None
    if dry_run and engine is None:
        log.info("dry run: results catch-up skipped (no database opened)")
    else:
        engine = engine or get_engine()
        try:
            with session_scope(engine) as s:
                oldest = oldest_unfinished(s, leagues, datetime.combine(
                    date_from, datetime.min.time(), UTC))
        except SQLAlchemyError as exc:  # e.g. a fresh database without tables
            log.warning("results catch-up skipped: %s", type(exc).__name__)
    if oldest and oldest < date_from:
        log.info("results catch-up: window starts %s (oldest unfinished match)", oldest)
        date_from = oldest
    resolver = TeamResolver.from_config()

    fd = fdorg_client()
    fixtures = parse_fdorg(fetch_fdorg(fd, leagues, date_from, date_to), resolver)
    xcheck = {}
    if use_espn:
        es = espn_client()
        # ESPN cross-checks the usual window only; catch-up matches (results) are not queried
        recent = [f for f in fixtures
                  if f.kickoff_utc >= datetime.combine(espn_from, datetime.min.time(), UTC)]
        for lg in leagues:
            ev = parse_espn(fetch_espn(es, lg, espn_days(recent, lg)), lg, resolver)
            xcheck[lg] = cross_check(recent, ev, lg)
    print(resolver.report_unmapped())
    totals = {
        "fixtures": len(fixtures),
        "by_status": dict(Counter(f.status for f in fixtures)),
        "by_league": dict(Counter(f.league for f in fixtures)),
        "espn_cross_check": xcheck,
        "fdorg_calls": fd.network_calls,
        "espn_calls": es.network_calls if use_espn else 0,
    }
    start = datetime.combine(date_from, datetime.min.time(), UTC)
    end = datetime.combine(date_to, datetime.max.time(), UTC)
    if dry_run:
        print(f"[dry-run] fixtures: {totals}")
        return totals

    engine = engine or get_engine()
    create_all(engine)
    with session_scope(engine) as s:
        sync_teams(s)
        ids = upsert_fixtures(s, [f.row() for f in fixtures])
        stale = stale_scheduled(s, fixtures, start, end, leagues)
    totals["upserted"] = len(ids)
    totals["scheduled_not_in_feed"] = len(stale)
    for m in stale:
        log.warning("match %s (%s %s v %s, %s) is scheduled in our DB but not in the feed; "
                    "check for a postponement", m.id, m.league, m.home_id, m.away_id,
                    f"{m.kickoff_utc:%Y-%m-%d %H:%M}")
    print(f"fixtures ingest: {totals}")
    return totals


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Upcoming fixtures from football-data.org.")
    parser.add_argument("--days", type=int, default=10)
    parser.add_argument("--leagues", nargs="*", default=list(LEAGUES), choices=list(LEAGUES))
    parser.add_argument("--no-espn", action="store_true", help="skip the ESPN cross-check")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ingest(args.days, args.leagues, not args.no_espn, args.dry_run)


if __name__ == "__main__":
    main()
