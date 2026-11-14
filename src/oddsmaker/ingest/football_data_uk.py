"""football-data.co.uk historical results and odds -> matches + odds_snapshots (source='fdcouk').

Run: python -m oddsmaker.ingest.football_data_uk [--leagues EPL ..] [--seasons 2425 ..] [--dry-run]

Notes on the CSVs (verified Nov 2026):
- `Time` is UK local time (Europe/London). 2017/18 and 2018/19 have no `Time`; those kickoffs are
  stored at 00:00 UTC on the match date (early, so it can never leak same-day information).
- Pre-match odds are collected by football-data.co.uk on Friday afternoon (weekend games) or
  Tuesday afternoon (midweek); the exact time isn't published. We store them as kind='pre_close'
  with taken_at = kickoff - 1 min, the only timestamp guaranteed to be no earlier than collection
  (no look-ahead). Don't use it for line-movement timing. Closing columns (`...C...`) are
  kind='closing', taken_at = kickoff.
- Full-time shots / shots on target (HS, AS, HST, AST) go to matches.home_shots etc.
- Max/Avg before 2019/20 come from BetBrain (`BbMx*`, `BbAv*`) and have no closing version.
- Pinnacle (`PS*`, `PSC*`) stops in mid-January 2026 and is absent from 2026/27 files.
- 2026/27 files carry match xG (`HxG`, `AxG`), stored in match_xg with source='fdcouk'.
- Odds snapshots are append-only: re-running never overwrites a stored price.
"""

from __future__ import annotations

import argparse
import io
import logging
from datetime import timedelta

import pandas as pd

from oddsmaker.config import CACHE_DIR, LEAGUES, current_season, seasons_between
from oddsmaker.db.append_only import insert_odds_snapshots
from oddsmaker.ingest.common import upsert_match_xg, upsert_matches
from oddsmaker.ingest.http import ONE_DAY, PoliteClient
from oddsmaker.teams import TeamResolver, sync_teams

log = logging.getLogger(__name__)

SOURCE = "fdcouk"
BASE_URL = "https://football-data.co.uk/mmz4281/{season}/{div}.csv"
UK_TZ = "Europe/London"
PRE_CLOSE_LEAD = timedelta(minutes=1)

STAT_COLUMNS = {"home_shots": "HS", "away_shots": "AS", "home_sot": "HST", "away_sot": "AST"}

# bookmaker -> (pre-match column prefixes, closing column prefixes); first prefix present wins.
ODDS_COLUMNS: dict[str, tuple[tuple[str, ...], tuple[str, ...]]] = {
    "pinnacle": (("PS",), ("PSC",)),
    "bet365": (("B365",), ("B365C",)),
    "betfair_exchange": (("BFE",), ("BFEC",)),
    "market_max": (("Max", "BbMx"), ("MaxC",)),
    "market_avg": (("Avg", "BbAv"), ("AvgC",)),
}


def fetch_csv(client: PoliteClient, league: str, season: str) -> bytes | None:
    div = LEAGUES[league].fdcouk
    path = CACHE_DIR / SOURCE / season / f"{div}.csv"
    # Completed seasons never change: cache forever. Current season: at most once a day.
    max_age = ONE_DAY if season == current_season() else None
    return client.get_cached(BASE_URL.format(season=season, div=div), path, max_age=max_age)


def read_csv(raw: bytes) -> pd.DataFrame:
    try:
        df = pd.read_csv(io.BytesIO(raw), encoding="utf-8-sig")
    except UnicodeDecodeError:
        df = pd.read_csv(io.BytesIO(raw), encoding="cp1252")
    df = df.loc[:, ~df.columns.astype(str).str.startswith("Unnamed")]
    keep = df[["HomeTeam", "AwayTeam", "Date"]].notna().all(axis=1)
    # Fully blank trailing lines are normal in these CSVs; partially blank rows are not.
    partial = int((~keep & df.notna().any(axis=1)).sum())
    if partial:
        log.warning("dropping %d rows missing HomeTeam/AwayTeam/Date", partial)
    return df[keep].copy()


def kickoff_utc(df: pd.DataFrame) -> pd.Series:
    dates = pd.to_datetime(df["Date"], dayfirst=True, format="mixed")
    if "Time" not in df or df["Time"].isna().all():
        return dates.dt.tz_localize("UTC")
    n_no_time = int(df["Time"].isna().sum())
    if n_no_time:
        log.warning("%d rows without Time; using 00:00 UK time", n_no_time)
    local = pd.to_datetime(
        dates.dt.strftime("%Y-%m-%d") + " " + df["Time"].fillna("00:00").astype(str),
        format="%Y-%m-%d %H:%M",
    )
    return local.dt.tz_localize(
        UK_TZ, ambiguous="NaT", nonexistent="shift_forward"
    ).dt.tz_convert("UTC")


def _int_or_none(v) -> int | None:
    return None if v is None or pd.isna(v) else int(v)


def _triplet(df: pd.DataFrame, prefixes: tuple[str, ...]) -> pd.DataFrame | None:
    for p in prefixes:
        cols = [f"{p}H", f"{p}D", f"{p}A"]
        if all(c in df for c in cols):
            out = df[cols].apply(pd.to_numeric, errors="coerce")
            out.columns = ["home", "draw", "away"]
            return out
    return None


def parse(df: pd.DataFrame, league: str, season: str, resolver: TeamResolver):
    """Return (match_rows, odds_rows, xg_rows); odds/xg rows carry a match `key`, not an id."""
    df = df.copy()
    df["home_id"] = [resolver.resolve(SOURCE, n, league) for n in df["HomeTeam"]]
    df["away_id"] = [resolver.resolve(SOURCE, n, league) for n in df["AwayTeam"]]
    df["kickoff"] = kickoff_utc(df)
    unmapped = int(df[["home_id", "away_id"]].isna().any(axis=1).sum())
    no_ko = int(df["kickoff"].isna().sum())  # e.g. an ambiguous DST fall-back time
    if unmapped or no_ko:
        log.warning("%s %s: dropping %d rows with unmapped teams, %d with no valid kickoff",
                    league, season, unmapped, no_ko)
    df = df.dropna(subset=["home_id", "away_id", "kickoff"])
    has_xg = "HxG" in df and "AxG" in df

    matches, xg = [], []
    for r in df.itertuples(index=False):
        key = (league, season, r.home_id, r.away_id)
        has_score = pd.notna(r.FTHG) and pd.notna(r.FTAG)
        stats = {col: _int_or_none(getattr(r, src, None)) for col, src in STAT_COLUMNS.items()}
        matches.append({
            **stats,
            "league": league, "season": season, "kickoff_utc": r.kickoff.to_pydatetime(),
            "home_id": r.home_id, "away_id": r.away_id,
            "home_goals": int(r.FTHG) if has_score else None,
            "away_goals": int(r.FTAG) if has_score else None,
            "status": "finished" if has_score else "scheduled",
        })
        if has_xg and pd.notna(r.HxG) and pd.notna(r.AxG):
            xg.append({"key": key, "source": SOURCE,
                       "home_xg": float(r.HxG), "away_xg": float(r.AxG)})

    odds, skipped_bad, incomplete = [], 0, {}
    for book, (pre, close) in ODDS_COLUMNS.items():
        for kind, prefixes in (("pre_close", pre), ("closing", close)):
            trip = _triplet(df, prefixes)
            if trip is None:
                continue
            complete = trip.notna().all(axis=1)
            sane = (trip > 1.0).all(axis=1)
            skipped_bad += int((complete & ~sane).sum())
            n_inc = int((~complete & trip.notna().any(axis=1)).sum())
            n_empty = int((~trip.notna().any(axis=1)).sum())
            if n_inc or n_empty:
                incomplete[f"{book}/{kind}"] = (n_inc, n_empty)
            for i in trip.index[complete & sane]:
                ko = df.at[i, "kickoff"].to_pydatetime()
                odds.append({
                    "key": (league, season, df.at[i, "home_id"], df.at[i, "away_id"]),
                    "source": SOURCE, "bookmaker": book, "kind": kind,
                    "taken_at": ko if kind == "closing" else ko - PRE_CLOSE_LEAD,
                    "home": float(trip.at[i, "home"]), "draw": float(trip.at[i, "draw"]),
                    "away": float(trip.at[i, "away"]),
                })
    if incomplete:
        log.info("%s %s: odds not stored (partial, empty) by book/kind: %s",
                 league, season, incomplete)
    if skipped_bad:
        log.warning("%s %s: skipped %d odds triplets with a price <= 1.0",
                    league, season, skipped_bad)
    return matches, odds, xg


def ingest(leagues: list[str], seasons: list[str], dry_run: bool = False, engine=None) -> dict:
    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine, session_scope

    client = PoliteClient()
    resolver = TeamResolver.from_config()
    totals = {"files": 0, "matches": 0, "odds_seen": 0, "odds_inserted": 0, "xg": 0}
    parsed = []
    for league in leagues:
        for season in seasons:
            raw = fetch_csv(client, league, season)
            if raw is None:
                log.warning("no file for %s %s", league, season)
                continue
            m, o, x = parse(read_csv(raw), league, season, resolver)
            log.info("%s %s: %d matches, %d odds rows, %d xG rows",
                     league, season, len(m), len(o), len(x))
            parsed.append((m, o, x))
            totals["files"] += 1
    print(resolver.report_unmapped())

    if dry_run:
        totals["matches"] = sum(len(m) for m, _, _ in parsed)
        totals["odds_seen"] = sum(len(o) for _, o, _ in parsed)
        totals["xg"] = sum(len(x) for _, _, x in parsed)
        print(f"[dry-run] {totals} (network calls: {client.network_calls})")
        return totals

    engine = engine or get_engine()
    create_all(engine)
    with session_scope(engine) as s:
        sync_teams(s)
        for m, o, x in parsed:
            ids = upsert_matches(s, m)
            totals["matches"] += len(m)
            totals["odds_seen"] += len(o)
            totals["odds_inserted"] += insert_odds_snapshots(
                s, [{**r, "match_id": ids[r["key"]]} for r in o]
            )
            totals["xg"] += upsert_match_xg(s, [{**r, "match_id": ids[r["key"]]} for r in x])
    print(f"fdcouk ingest: {totals} (network calls: {client.network_calls})")
    return totals


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Backfill football-data.co.uk results and odds.")
    parser.add_argument("--leagues", nargs="*", default=list(LEAGUES), choices=list(LEAGUES))
    parser.add_argument("--seasons", nargs="*", default=seasons_between())
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ingest(args.leagues, args.seasons, args.dry_run)


if __name__ == "__main__":
    main()
