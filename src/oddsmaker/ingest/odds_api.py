"""The Odds API -> odds_snapshots (source='odds_api'): Pinnacle plus Indiana sportsbooks, 1X2 only.

Run: python -m oddsmaker.ingest.odds_api [--mode auto|early|opening|pre_close] [--leagues EPL ..]
     [--max-credits 5] [--dry-run]

Every rule in "The Odds API budget" (CLAUDE.md):
- The free /v4/sports/{key}/events call comes first. Odds are fetched only for leagues with a
  kickoff in the next 72 h.
- Odds calls use markets=h2h and bookmakers= with at most 10 keys (config/bookmakers.yaml), so
  each costs 1 credit. The x-requests-last header is checked after every call; if a call ever
  costs more than 1 credit the run stops.
- Timing (mode auto, meant for a cron every 30 min):
    * opening: once a league has a kickoff within 72 h that has no Odds API snapshot yet, pull once
      (at most once per league per 24 h, so a match the books never price can't burn credits).
      The pull covers the next 5 days, so a whole Fri-Mon round is captured in one call.
    * pre_close: when a kickoff is 45-75 min away (lineups are out about 60 min before) and the
      league has had no paid pull in the last 40 min: one pull per kickoff window. Kickoffs at the
      same time share the call. Dedupe is per league (usage log + newest DB snapshot).
  The first snapshot of a match is stored as kind='opening', later ones as 'pre_close'. The closing
  line is the last pre_close snapshot before kickoff, picked at read time (append-only table).
- x-requests-remaining / -used / -last are logged on every call (log + the odds_api_usage table;
  Phase 6 moved it from a gitignored file so the guard works on a fresh GitHub runner).
- mode early (the 72 h workflow) runs only the opening branch of auto, with the same dedupe.
  The guard refuses a paid call when remaining < 50, when used + planned > 400 (our hard monthly
  budget), or when this calendar month's pace projects past 400.
- Historical-odds endpoints are never used.
- --dry-run makes only the free events calls and reports what it would buy.
The API key is passed as a query parameter and is stripped from every log line, exception and
cache file name (`ApiClient.secret_params`).
"""

from __future__ import annotations

import argparse
import calendar
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path

import yaml
from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from oddsmaker.config import LEAGUES, REPO_ROOT, get_settings
from oddsmaker.db.append_only import insert_odds_snapshots
from oddsmaker.db.models import OddsApiUsage, OddsSnapshot
from oddsmaker.ingest.api import ApiClient, ApiError
from oddsmaker.ingest.common import PRICEABLE_STATUS, find_match, snapshot_kind
from oddsmaker.teams import TeamResolver, sync_teams

log = logging.getLogger(__name__)

SOURCE = "odds_api"
BASE_URL = "https://api.the-odds-api.com/v4"
BOOKMAKERS_YAML = REPO_ROOT / "config" / "bookmakers.yaml"

MAX_BOOKMAKER_KEYS = 10  # more keys = more than 1 credit per call
MONTHLY_BUDGET = 400  # our hard limit (the free plan has 500)
MIN_REMAINING = 50
PACE_MIN_ELAPSED = 0.25  # don't extrapolate from the first week of a month
CREDITS_PER_CALL = 1
LOOKAHEAD = timedelta(hours=72)
PULL_HORIZON = timedelta(days=5)
PRE_CLOSE_FROM, PRE_CLOSE_TO = timedelta(minutes=45), timedelta(minutes=75)
PRE_CLOSE_DEDUP = timedelta(minutes=40)  # per league
OPENING_DEDUP = timedelta(hours=24)  # per league
KICKOFF_WARN = timedelta(minutes=15)


class BudgetRefused(RuntimeError):
    pass


# --- configuration ------------------------------------------------------------------------------

@dataclass(frozen=True)
class Bookmakers:
    sharp: str
    books: tuple[str, ...]

    @property
    def keys(self) -> tuple[str, ...]:
        return (self.sharp, *self.books)


def load_bookmakers(path: Path = BOOKMAKERS_YAML) -> Bookmakers:
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    bm = Bookmakers(raw["sharp"], tuple(raw["books"]))
    if len(set(bm.keys)) != len(bm.keys):
        raise ValueError("bookmakers.yaml: duplicate keys")
    if len(bm.keys) > MAX_BOOKMAKER_KEYS:
        raise ValueError(f"bookmakers.yaml: {len(bm.keys)} keys; at most {MAX_BOOKMAKER_KEYS} "
                         "keep each call at 1 credit")
    return bm


# --- credit guard -------------------------------------------------------------------------------

def _hdr_int(headers: dict, name: str) -> int | None:
    for k, v in headers.items():
        if k.lower() == name:
            try:
                return int(float(v))
            except (TypeError, ValueError):
                return None
    return None


@dataclass
class CreditGuard:
    """Credit limits from the odds_api_usage table (Phase 6: the log lives in the database, so
    the pace projection and dedupe work on a fresh GitHub runner)."""

    engine: Engine
    budget: int = MONTHLY_BUDGET
    min_remaining: int = MIN_REMAINING
    remaining: int | None = None
    used: int | None = None
    entries: list[dict] = field(default_factory=list)

    def record(self, endpoint: str, sport: str, headers: dict, status: int,
               now: datetime | None = None) -> dict:
        now = now or datetime.now(UTC)
        entry = {"ts": now, "endpoint": endpoint, "sport": sport,
                 "status": status, "remaining": _hdr_int(headers, "x-requests-remaining"),
                 "used": _hdr_int(headers, "x-requests-used"),
                 "last": _hdr_int(headers, "x-requests-last")}
        if entry["remaining"] is not None:
            self.remaining, self.used = entry["remaining"], entry["used"]
        log.info("odds-api %s %s: HTTP %s, x-requests-remaining=%s used=%s last=%s", endpoint,
                 sport, status, entry["remaining"], entry["used"], entry["last"])
        with Session(self.engine) as s:  # committed at once: survives a later failure
            s.add(OddsApiUsage(**entry))
            s.commit()
        self.entries.append(entry)
        return entry

    def load_state(self) -> None:
        """Last known remaining/used from the usage log (before any call this run)."""
        with Session(self.engine) as s:
            row = s.execute(select(OddsApiUsage.remaining, OddsApiUsage.used)
                            .where(OddsApiUsage.remaining.is_not(None))
                            .order_by(OddsApiUsage.ts.desc(), OddsApiUsage.id.desc())
                            .limit(1)).first()
        if row is not None:
            self.remaining, self.used = row

    def last_pull(self, sport: str) -> datetime | None:
        """Time of the last paid odds call for ``sport`` in the usage log."""
        with Session(self.engine) as s:
            return s.execute(select(func.max(OddsApiUsage.ts)).where(
                OddsApiUsage.endpoint == "odds", OddsApiUsage.sport == sport)).scalar()

    def spent_this_month(self, now: datetime) -> int:
        start = datetime(now.year, now.month, 1, tzinfo=UTC)
        with Session(self.engine) as s:
            return int(s.execute(select(func.coalesce(func.sum(OddsApiUsage.last), 0)).where(
                OddsApiUsage.ts >= start, OddsApiUsage.ts <= now)).scalar() or 0)

    def projected(self, planned: int, now: datetime) -> float:
        """This calendar month's credits, extrapolated linearly from the pace so far."""
        days = calendar.monthrange(now.year, now.month)[1]
        elapsed = (now.day - 1 + (now.hour + now.minute / 60) / 24) / days
        return (self.spent_this_month(now) + planned) / max(elapsed, PACE_MIN_ELAPSED)

    def check(self, planned: int, now: datetime | None = None) -> None:
        """Raise BudgetRefused unless ``planned`` more credits are within every limit."""
        now = now or datetime.now(UTC)
        if self.remaining is None:
            raise BudgetRefused("credits remaining unknown; make the free events call first")
        if self.remaining < self.min_remaining:
            raise BudgetRefused(f"x-requests-remaining={self.remaining} < {self.min_remaining}")
        if self.used is not None and self.used + planned > self.budget:
            raise BudgetRefused(f"used {self.used} + planned {planned} > budget {self.budget}")
        proj = self.projected(planned, now)
        if proj > self.budget:
            raise BudgetRefused(f"projected monthly use {proj:.0f} > budget {self.budget}")


# --- API ----------------------------------------------------------------------------------------

def make_client() -> ApiClient:
    key = get_settings().odds_api_key
    if not key:
        raise SystemExit("ODDS_API_KEY is not set (.env or Actions secret)")
    client = ApiClient(BASE_URL, SOURCE, secret_params=("apiKey",))
    client.api_key = key.get_secret_value()  # type: ignore[attr-defined]
    return client


def _iso(dt: datetime) -> str:
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def fetch_events(client: ApiClient, guard: CreditGuard, sport: str) -> list[dict]:
    """Free endpoint: upcoming events for a sport key (cached 10 min)."""
    before = client.network_calls
    data = client.get_json(f"/sports/{sport}/events", {"apiKey": client.api_key},
                           max_age=timedelta(minutes=10))
    if client.network_calls > before:
        entry = guard.record("events", sport, client.last_response_headers, 200)
        if entry["last"]:
            raise BudgetRefused(f"events call cost {entry['last']} credits; expected 0")
    return data


def fetch_odds(client: ApiClient, guard: CreditGuard, sport: str, bookmakers: Bookmakers,
               now: datetime) -> list[dict]:
    """Paid endpoint (1 credit): h2h decimal odds for the next PULL_HORIZON."""
    guard.check(CREDITS_PER_CALL, now)
    params = {"apiKey": client.api_key, "markets": "h2h", "oddsFormat": "decimal",
              "bookmakers": ",".join(bookmakers.keys), "dateFormat": "iso",
              "commenceTimeFrom": _iso(now), "commenceTimeTo": _iso(now + PULL_HORIZON)}
    assert params["markets"] == "h2h" and len(bookmakers.keys) <= MAX_BOOKMAKER_KEYS
    try:
        data = client.get_json(f"/sports/{sport}/odds", params, use_cache=False,
                               write_cache=False)
    except ApiError:
        # Counted as a spent credit and a pull: the provider may have charged for it, and the
        # gate / dedupe must not retry the same window at once.
        guard.record("odds", sport, {"x-requests-last": str(CREDITS_PER_CALL)}, 0,
                     datetime.now(UTC))
        raise
    entry = guard.record("odds", sport, client.last_response_headers, 200,
                         client.last_fetched_at or now)
    if entry["last"] is not None and entry["last"] > CREDITS_PER_CALL:
        raise BudgetRefused(f"odds call cost {entry['last']} credits; expected 1. Stopping.")
    return data


# --- parsing ------------------------------------------------------------------------------------

def parse_odds(events: list[dict], league: str, resolver: TeamResolver,
               bookmakers: Bookmakers) -> list[dict]:
    """[{home_id, away_id, commence, bookmaker, home, draw, away}] for complete 1X2 triplets."""
    out = []
    for ev in events:
        home = resolver.resolve(SOURCE, ev["home_team"], league)
        away = resolver.resolve(SOURCE, ev["away_team"], league)
        if not (home and away):
            continue
        commence = datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00"))
        for bm in ev.get("bookmakers", []):
            if bm["key"] not in bookmakers.keys:
                continue
            market = next((m for m in bm.get("markets", []) if m["key"] == "h2h"), None)
            if market is None:
                continue
            prices = {o["name"]: o.get("price") for o in market.get("outcomes", [])}
            trip = (prices.get(ev["home_team"]), prices.get("Draw"), prices.get(ev["away_team"]))
            if None in trip or len(prices) != 3 or not all(p > 1.0 for p in trip):
                log.warning("%s %s v %s: incomplete or invalid h2h prices %s; skipped",
                            bm["key"], ev["home_team"], ev["away_team"], prices)
                continue
            out.append({"home_id": home, "away_id": away, "commence": commence,
                        "bookmaker": bm["key"], "home": float(trip[0]),
                        "draw": float(trip[1]), "away": float(trip[2])})
    return out


# --- scheduling ---------------------------------------------------------------------------------

def last_snapshot_at(session: Session, match_id: int) -> datetime | None:
    q = (select(OddsSnapshot.taken_at)
         .where(OddsSnapshot.match_id == match_id, OddsSnapshot.source == SOURCE)
         .order_by(OddsSnapshot.taken_at.desc()).limit(1))
    return session.execute(q).scalar()


def last_league_pull(session: Session, league: str, guard: CreditGuard, sport: str
                     ) -> datetime | None:
    """When this league last had a paid odds call: the later of the usage log's last 'odds'
    entry and the newest Odds API snapshot of any of its matches (the DB survives CI runs,
    the gitignored log does not)."""
    from oddsmaker.db.models import Match
    q = (select(OddsSnapshot.taken_at).join(Match, Match.id == OddsSnapshot.match_id)
         .where(Match.league == league, OddsSnapshot.source == SOURCE)
         .order_by(OddsSnapshot.taken_at.desc()).limit(1))
    candidates = [t for t in (session.execute(q).scalar(), guard.last_pull(sport)) if t]
    return max(candidates) if candidates else None


def pull_reason(session: Session, league: str, events: list[dict], resolver: TeamResolver,
                now: datetime, mode: str, last_pull: datetime | None = None) -> str | None:
    """Why this league needs a paid odds call now (None = no call).

    Dedupe is per league, on its last paid pull, never per match: a match the books never
    price must not trigger a new call every tick (runaway credits).
    - pre_close: a kickoff 45-75 min away and no league pull in the last 40 min. With a
      30-min cron exactly one tick lands in the band, so one pull per kickoff window.
    - opening: a kickoff within 72 h with no Odds API snapshot, and no league pull in the
      last 24 h (at most one opening call per league per day, even if a match stays unpriced).
    Modes: auto = both rules; early = the opening rule only (the 72 h workflow); pre_close =
    forced by the tick workflow (which chose the window), except within 40 min of the last
    pull; opening = forced (manual use).
    """
    upcoming = []
    for ev in events:
        ko = datetime.fromisoformat(ev["commence_time"].replace("Z", "+00:00"))
        if not now < ko <= now + LOOKAHEAD:
            continue
        home = resolver.resolve(SOURCE, ev["home_team"], league)
        away = resolver.resolve(SOURCE, ev["away_team"], league)
        m = find_match(session, league, home, away, ko) if home and away else None
        if m is not None and m.status == PRICEABLE_STATUS:
            upcoming.append((ko, m))
    if not upcoming:
        return None  # nothing within 72 h: never pay
    since = (now - last_pull) if last_pull else None
    if mode == "opening":
        return "opening (forced)"
    if mode == "pre_close":
        # Forced by the tick workflow, which picks the kickoff window itself; still never twice
        # within the dedupe interval (a re-run tick must not buy the same window again).
        if since is not None and since < PRE_CLOSE_DEDUP:
            return None
        return "pre_close (forced)"
    if mode == "auto" and (since is None or since >= PRE_CLOSE_DEDUP):
        for ko, m in upcoming:
            if PRE_CLOSE_FROM <= ko - now <= PRE_CLOSE_TO:
                return f"pre_close: {m.home_id} v {m.away_id} kicks off {ko:%H:%M} UTC"
    if since is None or since >= OPENING_DEDUP:
        for _ko, m in upcoming:
            if last_snapshot_at(session, m.id) is None:
                return f"opening: {m.home_id} v {m.away_id} has no snapshot yet"
    return None


# --- job ----------------------------------------------------------------------------------------

def ingest(mode: str = "auto", leagues: list[str] | None = None, max_credits: int = 5,
           dry_run: bool = False, engine=None, now: datetime | None = None) -> dict:
    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine, session_scope

    leagues = leagues or list(LEAGUES)
    now = now or datetime.now(UTC)
    bookmakers = load_bookmakers()
    resolver = TeamResolver.from_config()
    engine = engine or get_engine()
    create_all(engine)
    client, guard = make_client(), CreditGuard(engine)
    guard.load_state()
    totals = {"credits_spent": 0, "leagues_pulled": [], "snapshots_seen": 0,
              "snapshots_inserted": 0, "unmatched_events": 0, "refused": None}

    with session_scope(engine) as s:
        if not dry_run:
            sync_teams(s)
        plan = []
        for lg in leagues:
            sport = LEAGUES[lg].odds_api
            events = fetch_events(client, guard, sport)
            reason = pull_reason(s, lg, events, resolver, now, mode,
                                 last_league_pull(s, lg, guard, sport))
            log.info("%s: %d events listed; %s", lg, len(events), reason or "no odds call needed")
            if reason:
                plan.append((lg, sport, reason))
        print(resolver.report_unmapped())
        print(f"plan: {len(plan)} odds call(s) = {len(plan) * CREDITS_PER_CALL} credit(s); "
              f"remaining={guard.remaining} used={guard.used}")
        if dry_run:
            for lg, _sport, reason in plan:
                print(f"[dry-run] would pull {lg}: {reason}")
            totals["planned"] = [p[0] for p in plan]
            return totals
        if len(plan) * CREDITS_PER_CALL > max_credits:
            log.warning("plan needs %d credits > --max-credits %d; pulling the first %d leagues",
                        len(plan), max_credits, max_credits)
            plan = plan[:max_credits]

        for lg, sport, reason in plan:
            try:
                events = fetch_odds(client, guard, sport, bookmakers, now)
            except BudgetRefused as exc:
                log.error("REFUSED odds call for %s: %s", lg, exc)
                totals["refused"] = str(exc)
                break
            totals["credits_spent"] += CREDITS_PER_CALL
            totals["leagues_pulled"].append(lg)
            # Stamp with the moment the response arrived, never the job start (no look-ahead).
            taken_at = client.last_fetched_at or datetime.now(UTC)
            rows, kinds = [], {}
            for r in parse_odds(events, lg, resolver, bookmakers):
                m = find_match(s, lg, r["home_id"], r["away_id"], r["commence"])
                if m is None:
                    totals["unmatched_events"] += 1
                    log.warning("no match in DB for %s %s v %s at %s (run ingest.fixtures)",
                                lg, r["home_id"], r["away_id"], r["commence"])
                    continue
                if (m.status != PRICEABLE_STATUS or m.kickoff_utc <= taken_at
                        or r["commence"] <= taken_at):
                    totals["skipped_not_upcoming"] = totals.get("skipped_not_upcoming", 0) + 1
                    continue
                if abs(m.kickoff_utc - r["commence"]) > KICKOFF_WARN:
                    log.warning("kickoff differs for match %s: ours %s, Odds API %s", m.id,
                                m.kickoff_utc, r["commence"])
                if m.id not in kinds:
                    kinds[m.id] = snapshot_kind(s, m.id, SOURCE)
                rows.append({"match_id": m.id, "source": SOURCE, "bookmaker": r["bookmaker"],
                             "kind": kinds[m.id], "taken_at": taken_at, "home": r["home"],
                             "draw": r["draw"], "away": r["away"]})
            n = insert_odds_snapshots(s, rows)
            totals["snapshots_seen"] += len(rows)
            totals["snapshots_inserted"] += n
            books = sorted({r["bookmaker"] for r in rows})
            log.info("%s (%s): %d events, %d snapshots inserted from %s", lg, reason,
                     len(events), n, books)
    totals["remaining"], totals["used"] = guard.remaining, guard.used
    print(f"odds_api ingest: {totals}")
    return totals


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Pinnacle + Indiana sportsbook 1X2 odds.")
    parser.add_argument("--mode", choices=("auto", "early", "opening", "pre_close"),
                        default="auto", help="early = only the opening pull, with its dedupe")
    parser.add_argument("--leagues", nargs="*", default=list(LEAGUES), choices=list(LEAGUES))
    parser.add_argument("--max-credits", type=int, default=5,
                        help="upper bound on credits this run may spend")
    parser.add_argument("--dry-run", action="store_true",
                        help="free events calls only; report the plan without buying odds")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ingest(args.mode, args.leagues, args.max_credits, args.dry_run)


if __name__ == "__main__":
    main()
