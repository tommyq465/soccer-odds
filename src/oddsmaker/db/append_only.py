"""Append-only enforcement for history tables (odds_snapshots, predictions, lineups,
pick_explanations).

Two layers:
1. Insert-only write helpers (`insert_odds_snapshots`, `insert_predictions`) that ingest jobs must
   use. Re-inserting an existing odds snapshot is a no-op (ON CONFLICT DO NOTHING), never an update.
2. A global ORM guard: any flush that would UPDATE or DELETE a row of an append-only model, and
   any ORM-enabled `update()`/`delete()` statement against those tables, raises AppendOnlyError.

Raw SQL through `Connection.execute(text(...))` bypasses the ORM and is not covered; don't do that.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from sqlalchemy import event, inspect
from sqlalchemy.dialects import postgresql, sqlite
from sqlalchemy.orm import Session

from oddsmaker.db.models import Lineup, OddsSnapshot, PickExplanation, Prediction

APPEND_ONLY_MODELS = (OddsSnapshot, Prediction, Lineup, PickExplanation)
APPEND_ONLY_TABLES = frozenset(m.__tablename__ for m in APPEND_ONLY_MODELS)


class AppendOnlyError(RuntimeError):
    pass


@event.listens_for(Session, "before_flush")
def _block_mutations(session: Session, _flush_context, _instances) -> None:
    for obj in session.deleted:
        if isinstance(obj, APPEND_ONLY_MODELS):
            raise AppendOnlyError(f"cannot delete from append-only table {obj.__tablename__}")
    for obj in session.dirty:
        if isinstance(obj, APPEND_ONLY_MODELS) and session.is_modified(obj):
            raise AppendOnlyError(f"cannot update append-only table {obj.__tablename__}")


@event.listens_for(Session, "do_orm_execute")
def _block_bulk_mutations(state) -> None:
    if not (state.is_update or state.is_delete):
        return
    table = getattr(state.statement, "table", None)
    if table is not None and table.name in APPEND_ONLY_TABLES:
        raise AppendOnlyError(f"bulk UPDATE/DELETE on append-only table {table.name}")


def dialect_insert(session: Session, model):
    """INSERT construct with ON CONFLICT support for the session's dialect."""
    name = session.get_bind().dialect.name
    if name == "sqlite":
        return sqlite.insert(model)
    if name == "postgresql":
        return postgresql.insert(model)
    raise NotImplementedError(f"unsupported dialect {name}")


_ODDS_COLS = ("match_id", "source", "bookmaker", "kind", "taken_at", "home", "draw", "away")
_SPREAD_COLS = ("spread_home", "spread_draw", "spread_away")  # optional


def insert_odds_snapshots(
    session: Session, rows: Iterable[Mapping[str, Any]], chunk: int = 2000
) -> int:
    """Insert odds snapshots; rows that already exist (same natural key) are left untouched.

    Returns the number of rows actually inserted.
    """
    rows = [{**{c: r[c] for c in _ODDS_COLS}, **{c: r.get(c) for c in _SPREAD_COLS}}
            for r in rows]
    inserted = 0
    for i in range(0, len(rows), chunk):
        stmt = (
            dialect_insert(session, OddsSnapshot)
            .values(rows[i : i + chunk])
            .on_conflict_do_nothing(
                index_elements=["match_id", "source", "bookmaker", "kind", "taken_at"]
            )
        )
        inserted += session.execute(stmt).rowcount or 0
    return inserted


def insert_predictions(session: Session, predictions: Iterable[Prediction]) -> int:
    """Add new predictions. Refuses objects that are already persistent (no overwrite)."""
    n = 0
    for p in predictions:
        if inspect(p).persistent or p.id is not None:
            raise AppendOnlyError("predictions are insert-only; create a new row instead")
        if not p.model_version:
            raise ValueError("prediction needs model_version")
        session.add(p)
        n += 1
    session.flush()
    return n


_LINEUP_COLS = ("match_id", "team_id", "player", "player_ref", "position", "starter",
                "formation", "source", "taken_at")


def insert_lineups(session: Session, rows: Iterable[Mapping[str, Any]]) -> int:
    """Insert lineup rows; an existing (match, team, source, player, taken_at) is left untouched."""
    rows = [{c: r.get(c) for c in _LINEUP_COLS} for r in rows]
    if not rows:
        return 0
    stmt = (
        dialect_insert(session, Lineup)
        .values(rows)
        .on_conflict_do_nothing(
            index_elements=["match_id", "team_id", "source", "player_ref", "taken_at"]
        )
    )
    return session.execute(stmt).rowcount or 0
