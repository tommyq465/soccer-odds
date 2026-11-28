"""Engine and session helpers."""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from sqlalchemy import Engine, create_engine, event
from sqlalchemy.orm import Session, sessionmaker

from oddsmaker.config import get_settings, normalize_database_url


def get_engine(url: str | None = None) -> Engine:
    """SQLite locally, Postgres (Supabase) when DATABASE_URL says so.

    Postgres: psycopg 3 with prepared statements off (Supabase's pooler on port 6543 runs in
    transaction mode, which cannot keep prepared statements) and pre-ping, so a connection the
    pooler closed between steps is replaced instead of failing the job.
    """
    url = normalize_database_url(url or get_settings().database_url)
    if url.startswith("sqlite:///") and ":memory:" not in url:
        Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
    if url.startswith("postgresql+psycopg"):
        engine = create_engine(url, pool_pre_ping=True, connect_args={"prepare_threshold": None})
    else:
        engine = create_engine(url)
    if engine.dialect.name == "sqlite":

        @event.listens_for(engine, "connect")
        def _fk_on(dbapi_conn, _record):
            cur = dbapi_conn.cursor()
            cur.execute("PRAGMA foreign_keys=ON")
            cur.close()

    return engine


@contextmanager
def session_scope(engine: Engine | None = None) -> Iterator[Session]:
    factory = sessionmaker(bind=engine or get_engine(), expire_on_commit=False)
    session = factory()
    try:
        yield session
        session.commit()
    except Exception:
        session.rollback()
        raise
    finally:
        session.close()
