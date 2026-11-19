"""Kalshi game markets -> odds_snapshots (source='kalshi', bookmaker='kalshi').

Run: python -m oddsmaker.ingest.kalshi [--leagues EPL ..] [--max-spread 0.06] [--dry-run]

Public market data, no key: https://external-api.kalshi.com/trade-api/v2
- Discovery: /series?tags=Soccer (cached 1 day) -> the game series whose title is our league's
  (verified 2026-11-19: KXEPLGAME "English Premier League Game", KXLALIGAGAME "La Liga Game",
  KXBUNDESLIGAGAME "Bundesliga Game", KXSERIEAGAME "Serie A Game", KXLIGUE1GAME "Ligue 1 Game").
- Each game event has three yes/no markets: home wins, away wins, "Tie" (90 minutes plus stoppage
  time, the same 1X2 a sportsbook settles). Event titles are "Home vs Away"; the event ticker
  carries the match date (KXEPLGAME-26NOV21MCIFUL). occurrence_datetime is NOT the kickoff (it is
  kickoff + 3 h), so matching uses the two team names and the ticker date (+/- 1 day).
- Stored per outcome: the yes midpoint as decimal odds (home/draw/away = 1/mid) and the bid-ask
  spread in dollars (spread_home/draw/away). A market whose spread is wider than 6 cents, or that
  has no two-sided quote, is skipped, and with it the event (a 1X2 snapshot needs all three).
- kind: the first Kalshi snapshot of a match is 'opening', later ones 'pre_close'.
- taken_at is when the prices were fetched (the cache file time on a cache hit), and a snapshot
  identical to the match's latest stored one is skipped, so re-running stores nothing new.
- Calls: one discovery call a day, one events call per league per run (cached 5 min).
"""

from __future__ import annotations

import argparse
import logging
import re
from collections import Counter
from datetime import UTC, date, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.orm import Session

from oddsmaker.config import LEAGUES
from oddsmaker.db.append_only import insert_odds_snapshots
from oddsmaker.db.models import OddsSnapshot
from oddsmaker.ingest.api import ApiClient
from oddsmaker.ingest.common import PRICEABLE_STATUS, find_match, snapshot_kind
from oddsmaker.teams import TeamResolver, sync_teams

log = logging.getLogger(__name__)

SOURCE = BOOKMAKER = "kalshi"
BASE_URL = "https://external-api.kalshi.com/trade-api/v2"
MAX_SPREAD = 0.06  # dollars (6 cents)
FIXTURE_WINDOW_DAYS = 10  # ingest.fixtures default
SERIES_TITLES = {
    "EPL": "English Premier League Game",
    "LALIGA": "La Liga Game",
    "BUN": "Bundesliga Game",
    "SERIEA": "Serie A Game",
    "LIGUE1": "Ligue 1 Game",
}
TIE = "Tie"
_TICKER_DATE = re.compile(r"-(\d{2})([A-Z]{3})(\d{2})")
_MONTHS = {m: i for i, m in enumerate(
    ("JAN", "FEB", "MAR", "APR", "MAY", "JUN", "JUL", "AUG", "SEP", "OCT", "NOV", "DEC"), 1)}


def make_client() -> ApiClient:
    return ApiClient(BASE_URL, SOURCE)


def discover_series(client: ApiClient, leagues: list[str]) -> dict[str, str]:
    """league -> series ticker, found by tag + exact title. Raises if a league has 0 or >1."""
    data = client.get_json("/series", {"tags": "Soccer"}, max_age=timedelta(days=1))
    found: dict[str, list[str]] = {lg: [] for lg in leagues}
    for s in data.get("series", []) or []:
        for lg in leagues:
            tags = s.get("tags") or []
            if s.get("title", "").strip() == SERIES_TITLES[lg] and "Soccer" in tags:
                found[lg].append(s["ticker"])
    out = {}
    for lg, tickers in found.items():
        if len(tickers) != 1:
            log.warning("Kalshi series discovery for %s found %s; skipping league", lg, tickers)
            continue
        out[lg] = tickers[0]
    log.info("Kalshi series: %s", out)
    return out


def fetch_events(client: ApiClient, series: str) -> tuple[list[dict], datetime]:
    """Open events with nested markets, and when they were fetched (oldest page)."""
    events, cursor, fetched = [], None, []
    for _ in range(10):  # pagination guard
        params = {"series_ticker": series, "status": "open", "with_nested_markets": "true",
                  "limit": 200}
        if cursor:
            params["cursor"] = cursor
        data = client.get_json("/events", params, max_age=timedelta(minutes=5))
        fetched.append(client.last_fetched_at)
        events += data.get("events", []) or []
        cursor = data.get("cursor")
        if not cursor:
            break
    return events, min(fetched)


def ticker_date(event_ticker: str) -> date | None:
    m = _TICKER_DATE.search(event_ticker)
    if not m or m.group(2) not in _MONTHS:
        return None
    return date(2000 + int(m.group(1)), _MONTHS[m.group(2)], int(m.group(3)))


def _price(v) -> float | None:
    try:
        return float(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def quote(market: dict) -> tuple[float, float] | None:
    """(midpoint, spread) in dollars, or None without a two-sided quote."""
    bid = _price(market.get("yes_bid_dollars"))
    ask = _price(market.get("yes_ask_dollars"))
    if bid is None and market.get("yes_bid") is not None:  # older integer-cents fields
        bid = market["yes_bid"] / 100.0
    if ask is None and market.get("yes_ask") is not None:
        ask = market["yes_ask"] / 100.0
    if bid is None or ask is None or bid <= 0 or ask >= 1 or ask < bid:
        return None
    return (bid + ask) / 2.0, ask - bid


def parse_event(event: dict, league: str, resolver: TeamResolver, max_spread: float,
                stats: Counter) -> dict | None:
    """{names, date, mids/spreads by team name and 'Tie'} or None if not storable."""
    markets = [m for m in event.get("markets", []) or [] if m.get("status") == "active"]
    by_side = {m.get("yes_sub_title", ""): m for m in markets}
    title = event.get("title", "")
    parts = [p.strip() for p in title.split(" vs ")]
    if len(parts) != 2 or TIE not in by_side or not all(p in by_side for p in parts):
        stats["unexpected_shape"] += 1
        log.warning("Kalshi %s: unexpected markets %s for %r; skipped",
                    event.get("event_ticker"), sorted(by_side), title)
        return None
    day = ticker_date(event.get("event_ticker", ""))
    ids = [resolver.resolve(SOURCE, p, league) for p in parts]
    if day is None or None in ids:
        stats["unmapped"] += 1
        return None
    quotes = {}
    for side in (*parts, TIE):
        q = quote(by_side[side])
        if q is None:
            stats["no_two_sided_quote"] += 1
            log.info("Kalshi %s: no two-sided quote for %r; event skipped",
                     event["event_ticker"], side)
            return None
        if q[1] > max_spread + 1e-9:
            stats["spread_too_wide"] += 1
            log.info("Kalshi %s: %r spread %.2f > %.2f; event skipped",
                     event["event_ticker"], side, q[1], max_spread)
            return None
        quotes[side] = q
    return {"ticker": event["event_ticker"], "date": day, "team_ids": ids, "names": parts,
            "quotes": quotes}


_COMPARE = ("home", "draw", "away", "spread_home", "spread_draw", "spread_away")


def same_as_latest(session: Session, row: dict) -> bool:
    """True when the match's latest Kalshi snapshot has the same prices and spreads (store
    changes only; the closing line is still the last snapshot before kickoff)."""
    q = (select(OddsSnapshot).where(OddsSnapshot.match_id == row["match_id"],
                                    OddsSnapshot.source == SOURCE)
         .order_by(OddsSnapshot.taken_at.desc()).limit(1))
    last = session.scalars(q).first()
    if last is None:
        return False
    return all(getattr(last, c) is not None and abs(getattr(last, c) - row[c]) < 1e-9
               for c in _COMPARE)


def ingest(leagues: list[str] | None = None, max_spread: float = MAX_SPREAD,
           dry_run: bool = False, engine=None, now: datetime | None = None) -> dict:
    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine, session_scope

    leagues = leagues or list(LEAGUES)
    now = now or datetime.now(UTC)
    client, resolver = make_client(), TeamResolver.from_config()
    series = discover_series(client, leagues)
    stats: Counter = Counter()
    parsed: list[tuple[str, dict, datetime]] = []
    for lg, ticker in series.items():
        events, fetched_at = fetch_events(client, ticker)
        stats["events"] += len(events)
        for ev in events:
            p = parse_event(ev, lg, resolver, max_spread, stats)
            if p:
                parsed.append((lg, p, fetched_at))
    print(resolver.report_unmapped())

    engine = engine or get_engine()
    create_all(engine)
    rows = []
    with session_scope(engine) as s:
        if not dry_run:
            sync_teams(s)
        for lg, p, fetched_at in parsed:
            noon = datetime.combine(p["date"], datetime.min.time(), UTC) + timedelta(hours=12)
            a, b = p["team_ids"]
            m = find_match(s, lg, a, b, noon, tolerance=timedelta(hours=36), either_order=True)
            if m is None:
                stats["no_db_match"] += 1
                # Kalshi lists games further ahead than our 10-day fixture window.
                far = noon > now + timedelta(days=FIXTURE_WINDOW_DAYS)
                (log.info if far else log.warning)(
                    "Kalshi %s: no match in DB for %s v %s around %s", p["ticker"], a, b,
                    p["date"])
                continue
            if m.kickoff_utc <= fetched_at or m.status != PRICEABLE_STATUS:
                stats["not_upcoming"] += 1
                continue
            name_of = dict(zip(p["team_ids"], p["names"], strict=True))
            mh, sh = p["quotes"][name_of[m.home_id]]
            md, sd = p["quotes"][TIE]
            ma, sa = p["quotes"][name_of[m.away_id]]
            row = {"match_id": m.id, "source": SOURCE, "bookmaker": BOOKMAKER,
                   "kind": snapshot_kind(s, m.id, SOURCE), "taken_at": fetched_at,
                   "home": 1.0 / mh, "draw": 1.0 / md, "away": 1.0 / ma,
                   "spread_home": round(sh, 4), "spread_draw": round(sd, 4),
                   "spread_away": round(sa, 4)}
            if same_as_latest(s, row):
                stats["unchanged"] += 1
                continue
            rows.append(row)
        stats["snapshots"] = len(rows)
        if not dry_run:
            stats["inserted"] = insert_odds_snapshots(s, rows)
    totals = {**dict(stats), "network_calls": client.network_calls}
    print(f"{'[dry-run] ' if dry_run else ''}kalshi ingest: {totals}")
    return totals


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Kalshi 1X2 midpoints and spreads.")
    parser.add_argument("--leagues", nargs="*", default=list(LEAGUES), choices=list(LEAGUES))
    parser.add_argument("--max-spread", type=float, default=MAX_SPREAD)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    ingest(args.leagues, args.max_spread, args.dry_run)


if __name__ == "__main__":
    main()
