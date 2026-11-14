"""Read-only data validation (the checks in .claude/agents/data-validator.md).

Run: python -m oddsmaker.jobs.validate [--database-url URL] [--strict]

Prints a pass/fail table and up to 20 offending rows per check. With --strict, exits 1 on FAIL.
Never writes to the database or the network (it reads cached source files for team names).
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
          UNION SELECT league, away_id FROM matches WHERE season = :s) GROUP BY league""", s=cur)
    if not rows:
        return Check("2. teams in current season", "SKIP", 0, f"no matches for {cur}")
    bad = [(lg, n, expected_teams(lg)) for lg, n in rows if n != expected_teams(lg)]
    return Check("2. teams in current season", "FAIL" if bad else "PASS", len(bad),
                 f"season {cur}: " + ", ".join(f"{lg}={n}" for lg, n in rows), bad)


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
    rows = [(src, lg, ", ".join(sorted(n))) for (src, lg), n in sorted(resolver.unmapped.items())]
    srcs = sorted(set(sources_seen))
    missing = [s for s in ("fdcouk", "understat") if s not in srcs]
    status = "FAIL" if rows else ("WARN" if missing else "PASS")
    detail = f"sources checked: {srcs}"
    if missing:
        detail += f"; NOT checked (no cached data): {missing}"
    return Check("3. team names map to team_id", status, sum(len(n) for n in
                 resolver.unmapped.values()), detail, rows)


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
    rows = _q(engine, """
        SELECT o.id, m.league, m.season, o.bookmaker, o.kind, o.home, o.draw, o.away,
               ROUND(1.0/o.home + 1.0/o.draw + 1.0/o.away, 4) AS ovr
        FROM odds_snapshots o JOIN matches m ON m.id = o.match_id""")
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
    matches = _q(engine, """
        SELECT league, DATE(kickoff_utc), home_id, away_id, COUNT(*) FROM matches
        GROUP BY league, DATE(kickoff_utc), home_id, away_id HAVING COUNT(*) > 1""")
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
    return Check("6. xG coverage >= 95%", "PASS" if cov >= XG_MIN_COVERAGE else "FAIL",
                 total - with_xg,
                 f"{with_xg}/{total} finished matches = {cov:.1%}; rows by source: {by_source}",
                 low[:MAX_ROWS])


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
    live = _q(engine, "SELECT COUNT(*) FROM odds_snapshots WHERE source != 'fdcouk'")[0][0]
    inj = _q(engine, "SELECT COUNT(*) FROM injuries")[0][0]
    if not live and not inj:
        return Check("8b. live tables freshness", "SKIP", 0,
                     "no live odds / fixtures / injuries pulls yet (later phase)")
    return Check("8b. live tables freshness", "WARN", 0,
                 f"live odds rows={live}, injuries rows={inj}; schedule-window check not "
                 "implemented yet")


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
    args = parser.parse_args(argv)
    results = run_all(get_engine(args.database_url))
    print(format_report(results))
    if args.strict and any(c.status == "FAIL" for c in results):
        sys.exit(1)


if __name__ == "__main__":
    main()
