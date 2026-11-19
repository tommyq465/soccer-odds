"""Shared idempotent writers for ingest jobs (matches and match_xg are upserted)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import func, select, tuple_
from sqlalchemy.orm import Session

from oddsmaker.db.append_only import dialect_insert
from oddsmaker.db.models import Match, MatchXG, OddsSnapshot

MatchKey = tuple[str, str, str, str]  # league, season, home_id, away_id

_STAT_COLS = ("home_shots", "away_shots", "home_sot", "away_sot")
_MATCH_COLS = ("league", "season", "kickoff_utc", "home_id", "away_id",
               "home_goals", "away_goals", "status", *_STAT_COLS)
_MATCH_UPDATE = ("kickoff_utc", "home_goals", "away_goals", "status", *_STAT_COLS)


def upsert_matches(
    session: Session, rows: Iterable[Mapping[str, Any]], chunk: int = 1000
) -> dict[MatchKey, int]:
    """Insert or update matches on (league, season, home_id, away_id). Returns key -> match id."""
    rows = list(rows)
    for i in range(0, len(rows), chunk):
        part = [{c: r.get(c) for c in _MATCH_COLS} for r in rows[i : i + chunk]]
        stmt = dialect_insert(session, Match).values(part)
        session.execute(stmt.on_conflict_do_update(
            index_elements=["league", "season", "home_id", "away_id"],
            set_={c: stmt.excluded[c] for c in _MATCH_UPDATE},
        ))
    return match_ids(session, [(r["league"], r["season"], r["home_id"], r["away_id"])
                               for r in rows])


def match_ids(session: Session, keys: Iterable[MatchKey], chunk: int = 200) -> dict[MatchKey, int]:
    keys = list(set(keys))
    out: dict[MatchKey, int] = {}
    cols = (Match.league, Match.season, Match.home_id, Match.away_id)
    for i in range(0, len(keys), chunk):
        q = select(Match.id, *cols).where(tuple_(*cols).in_(keys[i : i + chunk]))
        for mid, lg, se, h, a in session.execute(q):
            out[(lg, se, h, a)] = mid
    return out


def upsert_match_xg(session: Session, rows: Iterable[Mapping[str, Any]], chunk: int = 2000) -> int:
    rows = [{c: r[c] for c in ("match_id", "source", "home_xg", "away_xg")} for r in rows]
    for i in range(0, len(rows), chunk):
        stmt = dialect_insert(session, MatchXG).values(rows[i : i + chunk])
        session.execute(stmt.on_conflict_do_update(
            index_elements=["match_id", "source"],
            set_={"home_xg": stmt.excluded.home_xg, "away_xg": stmt.excluded.away_xg},
        ))
    return len(rows)


# --- live feeds ------------------------------------------------------------------------------

# Our match statuses. Live feeds map their own values onto these.
LIVE_STATUSES = ("scheduled", "live", "finished", "postponed", "suspended", "cancelled")
PRICEABLE_STATUS = "scheduled"

_FIXTURE_COLS = ("league", "season", "kickoff_utc", "home_id", "away_id",
                 "home_goals", "away_goals", "status")


def upsert_fixtures(session: Session, rows: Iterable[Mapping[str, Any]]) -> dict[MatchKey, int]:
    """Upsert fixtures from a live feed on (league, season, home_id, away_id).

    Unlike `upsert_matches`, this never touches shots, and it never clears a stored score: goals
    are only filled in when the feed has them (COALESCE). Kickoff and status follow the feed.
    """
    rows = list(rows)
    if not rows:
        return {}
    for r in rows:
        if r["status"] not in LIVE_STATUSES:
            raise ValueError(f"unknown status {r['status']!r}")
    part = [{c: r.get(c) for c in _FIXTURE_COLS} for r in rows]
    stmt = dialect_insert(session, Match).values(part)
    session.execute(stmt.on_conflict_do_update(
        index_elements=["league", "season", "home_id", "away_id"],
        set_={
            "kickoff_utc": stmt.excluded.kickoff_utc,
            "status": stmt.excluded.status,
            "home_goals": func.coalesce(stmt.excluded.home_goals, Match.home_goals),
            "away_goals": func.coalesce(stmt.excluded.away_goals, Match.away_goals),
        },
    ))
    return match_ids(session, [(r["league"], r["season"], r["home_id"], r["away_id"])
                               for r in rows])


def find_match(session: Session, league: str, home_id: str, away_id: str, near: datetime,
               tolerance: timedelta = timedelta(hours=36),
               either_order: bool = False) -> Match | None:
    """The match between two teams whose kickoff is closest to ``near`` (within ``tolerance``)."""
    pairs = [(home_id, away_id)] + ([(away_id, home_id)] if either_order else [])
    best = None
    for h, a in pairs:
        q = select(Match).where(
            Match.league == league, Match.home_id == h, Match.away_id == a,
            Match.kickoff_utc >= near - tolerance, Match.kickoff_utc <= near + tolerance)
        for m in session.scalars(q):
            if best is None or abs(m.kickoff_utc - near) < abs(best.kickoff_utc - near):
                best = m
    return best


def has_snapshot(session: Session, match_id: int, source: str) -> bool:
    q = select(OddsSnapshot.id).where(OddsSnapshot.match_id == match_id,
                                      OddsSnapshot.source == source).limit(1)
    return session.execute(q).first() is not None


def snapshot_kind(session: Session, match_id: int, source: str) -> str:
    """'opening' for the first live snapshot of a match from ``source``, then 'pre_close'.

    The closing line is the last pre_close snapshot taken before kickoff; it is identified at
    read time, never by relabelling a stored row (odds_snapshots is append-only).
    """
    return "pre_close" if has_snapshot(session, match_id, source) else "opening"
