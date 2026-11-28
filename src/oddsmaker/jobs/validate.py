"""Read-only data validation (the checks in .claude/agents/data-validator.md).

Run: python -m oddsmaker.jobs.validate [--database-url URL] [--strict] [--qa]

Prints a pass/fail table and up to 20 offending rows per check. With --strict, exits 1 on FAIL.
Never writes to the database or the network (it reads cached source files for team names).
With --qa, a FAIL starts the data-QA agent (agents/data_qa.py), which writes
reports/qa/<date>.md and may auto-apply alias mappings with confidence >= 0.95.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta

from sqlalchemy import Engine, text

from oddsmaker.config import (
    CACHE_DIR,
    LEAGUES,
    current_season,
    season_start_year,
    seasons_between,
)

MAX_ROWS = 20

# Overround bounds per bookmaker (sum of 1/odds). market_max is the best price across many
# books, so it is routinely below 1.00 and is not a bookmaker; it gets its own lower bound.
# The Betfair Exchange is a near-zero-margin market; small dips below 1.00 are normal.
OVERROUND_BOUNDS = {
    "pinnacle": (1.01, 1.06),
    "betfair_exchange": (0.98, 1.05),
    "market_max": (0.90, 1.05),
    "kalshi": (0.95, 1.05),  # exchange midpoints: no margin, sums near 1 (same bounds as check 4c)
}
DEFAULT_OVERROUND = (1.00, 1.15)
ODDS_MIN, ODDS_MAX = 1.01, 100.0
XG_MIN_COVERAGE = 0.95
# Known short seasons: (league, season) -> expected matches.
KNOWN_EXCEPTIONS = {("LIGUE1", "1920"): 279}  # COVID: season stopped after 279 matches


@dataclass
class Check:
    name: str
    status: str  # PASS | FAIL | WARN | SKIP
    count: int
    detail: str = ""
    rows: list = field(default_factory=list)
    data: dict = field(default_factory=dict)  # structured details for the data-QA agent


def expected_matches(league: str, season: str) -> int:
    if (league, season) in KNOWN_EXCEPTIONS:
        return KNOWN_EXCEPTIONS[(league, season)]
    if league == "BUN":
        return 306
    if league == "LIGUE1" and season_start_year(season) >= 2023:
        return 306
    return 380


def expected_teams(league: str) -> int:
    return 18 if league in ("BUN", "LIGUE1") else 20


def _utc_date(engine: Engine, col: str) -> str:
    """SQL for the UTC calendar date of a timestamp column (Postgres: independent of the
    session time zone; SQLite: the stored text is already UTC)."""
    if engine.dialect.name == "postgresql":
        return f"CAST(({col} AT TIME ZONE 'UTC') AS DATE)"
    return f"DATE({col})"


def _ts_param(engine: Engine, dt: datetime):
    """A timestamp bind parameter: SQLite compares the stored UTC text, so pass the same text;
    Postgres gets the tz-aware datetime itself (a text literal would be read in the session's
    time zone)."""
    if engine.dialect.name == "sqlite":
        return dt.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")
    return dt


def _q(engine: Engine, sql: str, **params) -> list[tuple]:
    with engine.connect() as c:
        return [tuple(r) for r in c.execute(text(sql), params)]


def check_match_counts(engine: Engine) -> Check:
    """Full LEAGUES x seasons grid, so a wholly missing league-season is flagged too."""
    cur = current_season()
    counts = {(lg, se): n for lg, se, n in _q(
        engine, "SELECT league, season, COUNT(*) FROM matches GROUP BY league, season")}
    bad = []
    for league in LEAGUES:
        for season in seasons_between():
            n = counts.get((league, season), 0)
            if season == cur:
                if n == 0:
                    bad.append((league, season, 0, "current season has no matches"))
                continue
            exp = expected_matches(league, season)
            if n != exp:
                bad.append((league, season, n, exp))
    return Check("1. match counts (completed seasons)", "FAIL" if bad else "PASS", len(bad),
                 f"{len(counts)} league-seasons present; exceptions: {KNOWN_EXCEPTIONS}", bad)


def check_teams_current(engine: Engine) -> Check:
    cur = current_season()
    rows = _q(engine, """
        SELECT league, COUNT(DISTINCT t) FROM (
          SELECT league, home_id AS t FROM matches WHERE season = :s
          UNION SELECT league, away_id FROM matches WHERE season = :s) AS sides
        GROUP BY league""", s=cur)
    if not rows:
        return Check("2. teams in current season", "SKIP", 0, f"no matches for {cur}")
    bad = [(lg, n, expected_teams(lg)) for lg, n in rows if n != expected_teams(lg)]
    return Check("2. teams in current season", "FAIL" if bad else "PASS", len(bad),
                 f"season {cur}: " + ", ".join(f"{lg}={n}" for lg, n in rows), bad)


def _check_live_names(resolver) -> list[str]:
    """Team names in cached live-API responses (data/cache/api/<source>/)."""
    seen = []
    api = CACHE_DIR / "api"
    by_fdorg = {lg.fdorg: code for code, lg in LEAGUES.items()}
    by_espn = {lg.espn: code for code, lg in LEAGUES.items()}
    by_odds = {lg.odds_api: code for code, lg in LEAGUES.items()}
    kalshi_series = {"KXEPLGAME": "EPL", "KXLALIGAGAME": "LALIGA", "KXBUNDESLIGAGAME": "BUN",
                     "KXSERIEAGAME": "SERIEA", "KXLIGUE1GAME": "LIGUE1"}

    def load(path):
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            return None

    for path in sorted((api / "fdorg").glob("matches-*.json")):
        for m in (load(path) or {}).get("matches", []):
            lg = by_fdorg.get(m.get("competition", {}).get("code"))
            if lg:
                for side in ("homeTeam", "awayTeam"):
                    resolver.resolve("fdorg", m[side].get("name") or "", lg)
                seen.append("fdorg")
    for path in sorted((api / "espn").glob("*_scoreboard-*.json")):
        lg = by_espn.get(path.name.split("_scoreboard")[0])
        for ev in (load(path) or {}).get("events", []) or []:
            for c in ev.get("competitions", [{}])[0].get("competitors", []):
                resolver.resolve("espn", c.get("team", {}).get("displayName", ""), lg)
            seen.append("espn")
    odds_files = [*(api / "odds_api").glob("sports_*_events-*.json"),
                  *(api / "odds_api").glob("sports_*_odds-*.json")]
    for path in sorted(odds_files):
        data = load(path)
        sport = path.name.removeprefix("sports_").rsplit("_", 1)[0]  # e.g. soccer_epl
        lg = by_odds.get(sport)
        if lg is None or not isinstance(data, list):
            continue
        for ev in data:
            resolver.resolve("odds_api", ev.get("home_team", ""), lg)
            resolver.resolve("odds_api", ev.get("away_team", ""), lg)
            seen.append("odds_api")
    for path in sorted((api / "kalshi").glob("events-*.json")):
        for ev in (load(path) or {}).get("events", []) or []:
            lg = kalshi_series.get(ev.get("series_ticker"))
            if lg is None:
                continue
            for m in ev.get("markets", []) or []:
                if m.get("yes_sub_title") and m["yes_sub_title"] != "Tie":
                    resolver.resolve("kalshi", m["yes_sub_title"], lg)
            seen.append("kalshi")
    for path in sorted((api / "espn_rosters").glob("*_teams-*.json")):  # ingest/squads.py
        lg = by_espn.get(path.name.split("_teams")[0])
        try:
            teams = (load(path) or {})["sports"][0]["leagues"][0]["teams"]
        except (KeyError, IndexError, TypeError):
            continue
        for t in teams:
            resolver.resolve("espn", (t.get("team") or {}).get("displayName", ""), lg)
        seen.append("espn")
    for path in sorted((api / "fpl").glob("bootstrap-static*.json")):
        for t in (load(path) or {}).get("teams", []):
            resolver.resolve("fpl", t.get("name", ""), "EPL")
        seen.append("fpl")
    return seen


def check_team_names(engine: Engine) -> Check:
    """Every name in cached source files maps to a canonical team (exact alias match)."""
    import pandas as pd

    from oddsmaker.ingest.football_data_uk import read_csv
    from oddsmaker.teams import TeamResolver

    del engine  # names are checked against config/teams.yaml, which ingest also uses
    resolver = TeamResolver.from_config()
    sources_seen = []
    for league, lg in LEAGUES.items():
        for path in sorted((CACHE_DIR / "fdcouk").glob(f"*/{lg.fdcouk}.csv")):
            df = read_csv(path.read_bytes())
            for name in pd.concat([df["HomeTeam"], df["AwayTeam"]]).unique():
                resolver.resolve("fdcouk", name, league)
            sources_seen.append("fdcouk")
    # Understat cache files are keyed by Understat's league id, so check alias existence only.
    for path in sorted((CACHE_DIR / "soccerdata" / "Understat").glob("league_*_season_*.json")):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except ValueError:
            continue
        for team in (data.get("teams") or {}).values():
            resolver.resolve("understat", team.get("title", ""))
        sources_seen.append("understat")
    sources_seen += _check_live_names(resolver)
    rows = [(src, lg, ", ".join(sorted(n))) for (src, lg), n in sorted(resolver.unmapped.items())]
    srcs = sorted(set(sources_seen))
    missing = [s for s in ("fdcouk", "understat") if s not in srcs]
    status = "FAIL" if rows else ("WARN" if missing else "PASS")
    detail = f"sources checked: {srcs}"
    if missing:
        detail += f"; NOT checked (no cached data): {missing}"
    return Check("3. team names map to team_id", status, sum(len(n) for n in
                 resolver.unmapped.values()), detail, rows,
                 {"unmapped": {k: sorted(v) for k, v in sorted(resolver.unmapped.items())}})


def check_odds_range(engine: Engine) -> Check:
    out_of_range = " OR ".join(f"{c} < {ODDS_MIN} OR {c} > {ODDS_MAX}"
                               for c in ("home", "draw", "away"))
    rows = _q(engine, f"""
        SELECT id, match_id, source, bookmaker, kind, home, draw, away FROM odds_snapshots
        WHERE {out_of_range} OR home IS NULL OR draw IS NULL OR away IS NULL""")
    n_null = sum(1 for r in rows if None in r[5:8])
    return Check("4a. odds within [1.01, 100], no NULLs", "FAIL" if rows else "PASS", len(rows),
                 f"{n_null} with NULL prices", rows[:MAX_ROWS])


def check_overround(engine: Engine) -> Check:
    # Overround computed in Python: Postgres has no ROUND(double precision, int).
    rows = [r + (round(1.0 / r[5] + 1.0 / r[6] + 1.0 / r[7], 4),) for r in _q(engine, """
        SELECT o.id, m.league, m.season, o.bookmaker, o.kind, o.home, o.draw, o.away
        FROM odds_snapshots o JOIN matches m ON m.id = o.match_id
        WHERE o.home > 0 AND o.draw > 0 AND o.away > 0""")]
    bad = []
    spec_bad = 0  # against the agent spec's flat bounds (1.00-1.15; Pinnacle 1.01-1.06)
    for r in rows:
        lo, hi = OVERROUND_BOUNDS.get(r[3], DEFAULT_OVERROUND)
        if not lo <= r[8] <= hi:
            bad.append(r)
        slo, shi = (1.01, 1.06) if r[3] == "pinnacle" else DEFAULT_OVERROUND
        spec_bad += not slo <= r[8] <= shi
    share = len(bad) / max(len(rows), 1)
    by_book = {}
    for r in bad:
        by_book[(r[3], r[4])] = by_book.get((r[3], r[4]), 0) + 1
    # A handful of feed errors in ~10^5 rows is expected in scraped odds; flag, don't fail.
    status = "PASS" if not bad else ("WARN" if share < 0.005 else "FAIL")
    worst = sorted(bad, key=lambda r: -abs(r[8] - 1.04))[:MAX_ROWS]
    return Check("4b. 1X2 overround per snapshot", status, len(bad),
                 f"{share:.3%} of {len(rows)}; by (book, kind): {by_book}; "
                 f"vs flat spec bounds incl. market_max: {spec_bad}", worst)


def check_kalshi(engine: Engine) -> Check:
    rows = _q(engine, """
        SELECT id, match_id, home, draw, away, 1.0/home + 1.0/draw + 1.0/away
        FROM odds_snapshots WHERE source = 'kalshi'""")
    if not rows:
        return Check("4c. Kalshi midpoints sum to ~1", "SKIP", 0, "no Kalshi data yet")
    bad = [r for r in rows if not 0.95 <= r[5] <= 1.05]
    return Check("4c. Kalshi midpoints sum to ~1", "FAIL" if bad else "PASS", len(bad),
                 f"{len(rows)} snapshots", bad[:MAX_ROWS])


def check_duplicates(engine: Engine) -> Check:
    odds = _q(engine, """
        SELECT match_id, source, bookmaker, kind, taken_at, COUNT(*) FROM odds_snapshots
        GROUP BY match_id, source, bookmaker, kind, taken_at HAVING COUNT(*) > 1""")
    day = _utc_date(engine, "kickoff_utc")
    matches = _q(engine, f"""
        SELECT league, {day}, home_id, away_id, COUNT(*) FROM matches
        GROUP BY league, {day}, home_id, away_id HAVING COUNT(*) > 1""")
    rows = [("odds",) + r for r in odds] + [("match",) + r for r in matches]
    return Check("5. duplicates", "FAIL" if rows else "PASS", len(rows), "", rows[:MAX_ROWS])


def check_xg_coverage(engine: Engine) -> Check:
    rows = _q(engine, """
        SELECT m.league, m.season, COUNT(*),
               SUM(CASE WHEN EXISTS (SELECT 1 FROM match_xg x WHERE x.match_id = m.id)
                   THEN 1 ELSE 0 END)
        FROM matches m WHERE m.status = 'finished' GROUP BY m.league, m.season""")
    total = sum(r[2] for r in rows)
    with_xg = sum(r[3] for r in rows)
    cov = with_xg / total if total else 0.0
    low = [(lg, se, n, k, f"{k / n:.0%}") for lg, se, n, k in rows if k / n < XG_MIN_COVERAGE]
    by_source = dict(_q(engine, "SELECT source, COUNT(*) FROM match_xg GROUP BY source"))
    status = "PASS" if cov >= XG_MIN_COVERAGE else "FAIL"
    detail = f"{with_xg}/{total} finished matches = {cov:.1%}; rows by source: {by_source}"
    if status == "FAIL" and "understat" not in by_source:
        detail += f"; {KNOWN_FAILURE_NOTE}"
    return Check("6. xG coverage >= 95%", status, total - with_xg, detail, low[:MAX_ROWS])


KNOWN_FAILURE_NOTE = "KNOWN: Understat backfill blocked (docs/TODO.md)"


def is_known_failure(c: Check) -> bool:
    """A FAIL that is already tracked in docs/TODO.md: the scheduled run reports it but does
    not open an issue or call the data-QA agent for it. Only check 6 while no Understat rows
    exist at all; any other FAIL, or a short coverage once Understat data exists, still counts."""
    return c.status == "FAIL" and c.name.startswith("6.") and KNOWN_FAILURE_NOTE in c.detail


def check_consistency(engine: Engine) -> Check:
    bad = []
    bad += [("goals but not finished",) + r for r in _q(engine, """
        SELECT id, league, season, status FROM matches
        WHERE home_goals IS NOT NULL AND away_goals IS NOT NULL AND status != 'finished'""")]
    bad += [("finished without score",) + r for r in _q(engine, """
        SELECT id, league, season, status FROM matches
        WHERE status = 'finished' AND (home_goals IS NULL OR away_goals IS NULL)""")]
    # Kickoffs: must be tz-aware UTC. The ORM type rejects naive datetimes on write; here we
    # check the stored values read back as UTC and fall on the right calendar range.
    from sqlalchemy.orm import Session

    from oddsmaker.db.models import Match

    if engine.dialect.name == "postgresql":
        # Postgres stores timestamptz (an absolute instant), so a local-time write is impossible
        # once the column has that type; check the type itself.
        bad += [("kickoff_utc column is not timestamptz",) + r for r in _q(engine, """
            SELECT table_name, column_name, data_type FROM information_schema.columns
            WHERE table_name = 'matches' AND column_name = 'kickoff_utc'
              AND data_type != 'timestamp with time zone'""")]
    if engine.dialect.name == "sqlite":
        # UTCDateTime writes UTC as 'YYYY-MM-DD HH:MM:SS.ffffff' (26 chars, no offset); anything
        # else was written around the ORM and may be local time.
        bad += [("raw kickoff not ORM-UTC format",) + r for r in _q(engine, """
            SELECT id, league, season, kickoff_utc FROM matches
            WHERE typeof(kickoff_utc) != 'text' OR length(kickoff_utc) != 26""")]
    with Session(engine) as s:
        for m in s.query(Match).yield_per(5000):
            ko = m.kickoff_utc
            if ko is None or ko.utcoffset() != timedelta(0):
                bad.append(("kickoff not UTC", m.id, m.league, m.season, str(ko)))
                continue
            y0 = season_start_year(m.season)
            if not (datetime(y0, 7, 1, tzinfo=UTC) <= ko < datetime(y0 + 1, 9, 1, tzinfo=UTC)):
                bad.append(("kickoff outside season", m.id, m.league, m.season, str(ko)))
    return Check("7. consistency (status, scores, UTC kickoffs)", "FAIL" if bad else "PASS",
                 len(bad), "", bad[:MAX_ROWS])


def check_shots(engine: Engine) -> Check:
    """Shots / shots on target present and consistent. Goals > SOT is fine (own goals)."""
    n_fin = _q(engine, "SELECT COUNT(*) FROM matches WHERE status = 'finished'")[0][0]
    missing = _q(engine, """
        SELECT 'missing', id, league, season, home_id, away_id FROM matches
        WHERE status = 'finished' AND (home_shots IS NULL OR away_shots IS NULL
                                       OR home_sot IS NULL OR away_sot IS NULL)""")
    impossible = _q(engine, """
        SELECT 'sot > shots', id, league, season, home_shots, away_shots, home_sot, away_sot
        FROM matches WHERE home_sot > home_shots OR away_sot > away_shots""")
    bad = missing + impossible
    if not bad:
        status = "PASS"
    else:
        status = "FAIL" if len(missing) > 0.01 * max(n_fin, 1) else "WARN"
    return Check("9. shots / shots on target", status, len(bad),
                 f"{len(missing)} missing, {len(impossible)} with SOT > shots "
                 f"(source errors, stored as given)", bad[:MAX_ROWS])


def check_freshness(engine: Engine) -> Check:
    cur = current_season()
    rows = _q(engine, "SELECT MAX(kickoff_utc) FROM matches WHERE season = :s "
                      "AND status = 'finished'", s=cur)
    latest = rows[0][0] if rows else None
    if latest is None:
        return Check("8a. results freshness", "WARN", 0, f"no finished matches in {cur}")
    latest_dt = datetime.fromisoformat(str(latest)).replace(tzinfo=UTC)
    age = datetime.now(UTC) - latest_dt
    status = "PASS" if age <= timedelta(days=14) else "WARN"
    return Check("8a. results freshness", status, 0,
                 f"latest finished {cur} match {latest_dt:%Y-%m-%d} ({age.days} d ago)")


def check_live_freshness(engine: Engine) -> Check:
    """Live pulls are inside their schedule windows (Phase 4 jobs).

    - odds_api: every scheduled match kicking off in the next 72 h has an Odds API snapshot
      (the opening pull happens once a league has a kickoff within 72 h).
    - kalshi: the latest Kalshi snapshot is under 24 h old when there are upcoming matches
      (change-only storage, so a quiet market can legitimately be older; WARN, not FAIL).
    - fixtures: no match still 'scheduled' more than 3 h after its kickoff (results/postponements
      not picked up).
    - injuries: the latest FPL record is under 7 days old (change log, so quiet weeks are normal).
    """
    now = datetime.now(UTC)
    live = _q(engine, "SELECT COUNT(*) FROM odds_snapshots WHERE source != 'fdcouk'")[0][0]
    inj = _q(engine, "SELECT COUNT(*) FROM injuries")[0][0]
    if not live and not inj:
        return Check("8b. live tables freshness", "SKIP", 0, "no live pulls yet")

    def ts(v):
        return None if v is None else datetime.fromisoformat(str(v)).replace(tzinfo=UTC)

    def at(dt):
        return _ts_param(engine, dt)

    soon = _q(engine, """
        SELECT m.id, m.league, m.kickoff_utc,
               (SELECT COUNT(*) FROM odds_snapshots o
                WHERE o.match_id = m.id AND o.source = 'odds_api') AS n
        FROM matches m WHERE m.status = 'scheduled' AND m.kickoff_utc > :now
          AND m.kickoff_utc <= :end""", now=at(now), end=at(now + timedelta(hours=72)))
    missing_odds = [("no odds_api snapshot", r[0], r[1], str(r[2])) for r in soon if not r[3]]
    stale_fixtures = [("still scheduled after kickoff", r[0], r[1], str(r[2])) for r in _q(
        engine, "SELECT id, league, kickoff_utc FROM matches WHERE status = 'scheduled' "
                "AND kickoff_utc < :t", t=at(now - timedelta(hours=3)))]
    last_kalshi = ts(_q(engine, "SELECT MAX(taken_at) FROM odds_snapshots "
                                "WHERE source = 'kalshi'")[0][0])
    last_inj = ts(_q(engine, "SELECT MAX(taken_at) FROM injuries")[0][0])
    problems = missing_odds + stale_fixtures
    notes = []
    if soon and (last_kalshi is None or now - last_kalshi > timedelta(hours=24)):
        problems.append(("kalshi older than 24 h", str(last_kalshi)))
    if last_inj is None or now - last_inj > timedelta(days=7):
        problems.append(("FPL injuries older than 7 days", str(last_inj)))
    n_lineups = _q(engine, "SELECT COUNT(*) FROM lineups")[0][0] if _has_table(
        engine, "lineups") else 0
    notes.append(f"{len(soon)} matches in next 72 h, {len(soon) - len(missing_odds)} with "
                 f"odds_api; last kalshi {last_kalshi:%Y-%m-%d %H:%M}" if last_kalshi else
                 f"{len(soon)} matches in next 72 h")
    notes.append(f"last injuries {last_inj:%Y-%m-%d %H:%M}" if last_inj else "no injuries")
    notes.append(f"lineup rows={n_lineups}")
    return Check("8b. live tables freshness", "WARN" if problems else "PASS", len(problems),
                 "; ".join(notes), problems)


def _has_table(engine: Engine, name: str) -> bool:
    from sqlalchemy import inspect
    return name in inspect(engine).get_table_names()


CHECKS = (check_match_counts, check_teams_current, check_team_names, check_odds_range,
          check_overround, check_kalshi, check_duplicates, check_xg_coverage, check_consistency,
          check_freshness, check_live_freshness, check_shots)


def run_all(engine: Engine) -> list[Check]:
    return [fn(engine) for fn in CHECKS]


def format_report(results: list[Check]) -> str:
    w = max(len(c.name) for c in results)
    lines = [f"{'check'.ljust(w)}  result  count  detail", "-" * (w + 40)]
    for c in results:
        lines.append(f"{c.name.ljust(w)}  {c.status:<6}  {c.count:>5}  {c.detail}")
    for c in results:
        if c.rows:
            lines.append(f"\n[{c.status}] {c.name} - offending rows (max {MAX_ROWS}):")
            lines += [f"  {r}" for r in c.rows[:MAX_ROWS]]
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    from oddsmaker.db.session import get_engine

    parser = argparse.ArgumentParser(description="Validate the oddsmaker database (read-only).")
    parser.add_argument("--database-url")
    parser.add_argument("--strict", action="store_true", help="exit 1 if any check FAILs")
    parser.add_argument("--no-apply", action="store_true",
                        help="with --qa: propose aliases only, never edit config/teams.yaml")
    parser.add_argument("--qa", action="store_true",
                        help="on FAIL, run the data-QA agent (LLM; writes reports/qa/<date>.md)")
    args = parser.parse_args(argv)
    engine = get_engine(args.database_url)
    results = run_all(engine)
    print(format_report(results))
    if args.qa and any(c.status == "FAIL" for c in results):
        from oddsmaker.agents import data_qa
        from oddsmaker.db.schema import create_all
        from oddsmaker.db.state import DbState

        create_all(engine)
        data_qa.run(results, state=DbState(engine), auto_apply=not args.no_apply)
    if args.strict and any(c.status == "FAIL" for c in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
