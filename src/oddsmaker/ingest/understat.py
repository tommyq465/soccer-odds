"""Understat match xG via soccerdata -> match_xg (source='understat').

Run: python -m oddsmaker.ingest.understat [--leagues EPL ...] [--seasons 2425 ...] [--dry-run]

Etiquette: one soccerdata reader per run, using a plain `requests` session with our User-Agent
(not soccerdata's browser-impersonating TLS client), throttled to >= 3 s between requests and
gated by robots.txt. If every needed cache file is fresh the run makes no requests at all;
otherwise it hits the homepage once (cookies) plus one getLeagueData per missing/stale season.
Completed seasons are cached forever; the current season is refreshed at most once a day.
Any failure stops the run (no retries); try again the next day.
Matches are joined to ours on (league, season, home_id, away_id), so ingest fdcouk first.
"""

from __future__ import annotations

import argparse
import logging
from datetime import timedelta

import pandas as pd

from oddsmaker.config import CACHE_DIR, LEAGUES, current_season, seasons_between
from oddsmaker.ingest.common import match_ids, upsert_match_xg
from oddsmaker.ingest.http import ONE_DAY, PoliteClient, cache_is_fresh
from oddsmaker.teams import TeamResolver, sync_teams

log = logging.getLogger(__name__)

SOURCE = "understat"
SD_DIR = CACHE_DIR / "soccerdata" / "Understat"
UNDERSTAT_URL = "https://understat.com/"


class UnderstatUnavailable(RuntimeError):
    pass


def purge_invalid_cache() -> int:
    """soccerdata caches whatever it gets, including Understat's HTML maintenance page."""
    removed = 0
    for path in SD_DIR.glob("*.json"):
        head = path.read_bytes()[:1].strip()
        if head not in (b"{", b"["):
            path.unlink()
            removed += 1
    if removed:
        log.warning("removed %d invalid (non-JSON) Understat cache files", removed)
    return removed


class _ThrottledSession:
    """Minimal session wrapper: soccerdata's Understat reader only calls `.get`."""

    def __init__(self, client: PoliteClient):
        self.client = client
        self.headers = client.session.headers

    def get(self, url, **kwargs):
        self.client.check_robots(url)
        self.client.throttle.wait()
        self.client.network_calls += 1
        kwargs.setdefault("timeout", 30)
        return self.client.session.get(url, **kwargs)


def make_reader(leagues: list[str], seasons: list[str], client: PoliteClient):
    import soccerdata as sd  # slow import; keep it local

    # soccerdata keys its league map on the class name, so the subclass must stay "Understat".
    class Understat(sd.Understat):
        def _init_session(self, headers=None):  # replaces soccerdata's tls_requests client
            return _ThrottledSession(client)

    return Understat(leagues=[LEAGUES[lg].soccerdata for lg in leagues],
                           seasons=seasons, data_dir=SD_DIR)


def _all_cached(reader, max_age: timedelta) -> bool | None:
    """True if every season file is usable from cache; None if we can't tell offline."""
    if not cache_is_fresh(SD_DIR / "leagues.json", None):
        return None
    reader._cookies_initialized = True  # read league/season ids from cache, no homepage hit
    try:
        df_seasons = reader.read_seasons()
    finally:
        reader._cookies_initialized = False
    cur = current_season()
    for (_league, season), row in df_seasons.iterrows():
        f = SD_DIR / f"league_{row['league_id']}_season_{row['season_id']}.json"
        if not cache_is_fresh(f, max_age if season == cur else None):
            return False
    return True


def fetch_all(
    leagues: list[str], seasons: list[str], max_age: timedelta = ONE_DAY
) -> pd.DataFrame:
    purge_invalid_cache()
    client = PoliteClient()
    reader = make_reader(leagues, seasons, client)
    try:
        cached = _all_cached(reader, max_age)
        if cached:
            reader._cookies_initialized = True  # nothing to download: skip the homepage too
        cur_file_fresh = bool(cached)
        # force_cache=True -> current season served from cache; completed seasons always are.
        df = reader.read_schedule(force_cache=cur_file_fresh).reset_index()
    except ValueError as exc:  # JSONDecodeError: got an HTML page instead of data
        purge_invalid_cache()
        log.error("Understat returned non-JSON (site down?); stopping, retry tomorrow")
        raise UnderstatUnavailable(str(exc)) from exc
    except Exception:
        purge_invalid_cache()
        log.error("Understat fetch failed; stopping, retry tomorrow")
        raise
    finally:
        log.info("understat network calls this run: %d", client.network_calls)
    by_sd = {v.soccerdata: k for k, v in LEAGUES.items()}
    df["our_league"] = df["league"].map(by_sd)
    df["our_season"] = df["season"].astype(str)
    for (lg, se), n in df.groupby(["our_league", "our_season"]).size().items():
        log.info("understat %s %s: %d matches", lg, se, n)
    return df


def to_rows(df: pd.DataFrame, resolver: TeamResolver) -> list[dict]:
    """Rows with a match `key`; drops matches without xG yet (unplayed) or with unmapped teams."""
    rows = []
    for r in df.itertuples(index=False):
        if pd.isna(r.home_xg) or pd.isna(r.away_xg) or not bool(r.is_result):
            continue
        home = resolver.resolve(SOURCE, r.home_team, r.our_league)
        away = resolver.resolve(SOURCE, r.away_team, r.our_league)
        if home is None or away is None:
            continue
        rows.append({"key": (r.our_league, r.our_season, home, away), "source": SOURCE,
                     "home_xg": float(r.home_xg), "away_xg": float(r.away_xg)})
    return rows


def ingest(leagues: list[str], seasons: list[str], dry_run: bool = False, engine=None) -> dict:
    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine, session_scope

    try:
        df = fetch_all(leagues, seasons)
    except Exception as exc:  # noqa: BLE001 - reported, and the job exits non-zero
        print(f"understat unavailable: {exc}")
        return {"unmapped": 0, "failed": True}
    resolver = TeamResolver.from_config()
    rows = to_rows(df, resolver) if len(df) else []
    print(resolver.report_unmapped())
    totals = {"understat_matches": len(df), "with_xg_mapped": len(rows), "written": 0,
              "no_match_in_db": 0,
              "unmapped": sum(len(v) for v in resolver.unmapped.values())}
    if totals["unmapped"]:
        log.error("%d unmapped Understat team names; their matches were skipped",
                  totals["unmapped"])
    if dry_run:
        print(f"[dry-run] {totals}")
        return totals

    engine = engine or get_engine()
    create_all(engine)
    with session_scope(engine) as s:
        sync_teams(s)
        ids = match_ids(s, [r["key"] for r in rows])
        missing = [r["key"] for r in rows if r["key"] not in ids]
        for key in missing[:20]:
            log.warning("understat match not found in matches table: %s", key)
        totals["no_match_in_db"] = len(missing)
        totals["written"] = upsert_match_xg(
            s, [{**r, "match_id": ids[r["key"]]} for r in rows if r["key"] in ids]
        )
    print(f"understat ingest: {totals}")
    return totals


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Backfill Understat match xG.")
    parser.add_argument("--leagues", nargs="*", default=list(LEAGUES), choices=list(LEAGUES))
    parser.add_argument("--seasons", nargs="*", default=seasons_between())
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    totals = ingest(args.leagues, args.seasons, args.dry_run)
    if totals.get("failed"):
        raise SystemExit("understat fetch failed; see log")
    if totals.get("unmapped"):
        raise SystemExit("unmapped Understat team names: add them to config/teams.yaml")


if __name__ == "__main__":
    main()
