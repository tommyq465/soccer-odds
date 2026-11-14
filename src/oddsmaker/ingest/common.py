"""Shared idempotent writers for ingest jobs (matches and match_xg are upserted)."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import select, tuple_
from sqlalchemy.orm import Session

from oddsmaker.db.append_only import dialect_insert
from oddsmaker.db.models import Match, MatchXG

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
