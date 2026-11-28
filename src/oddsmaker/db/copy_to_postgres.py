"""One-time copy of the local SQLite history into Supabase Postgres.

Run: python -m oddsmaker.db.copy_to_postgres [--source sqlite:///data/odds.db]
         [--target-env SUPABASE_DATABASE_URL] [--resume] [--dry-run]

- The target URL is read from an environment variable (default SUPABASE_DATABASE_URL, which may
  sit in .env), never from the command line, so it stays out of shell history and logs. Only
  the host part is printed (password hidden).
- Creates the schema on the target (db/schema.create_all), then copies every table in foreign-key
  order with the original ids, in chunks, through SQLAlchemy Core with the model types (so
  timestamps arrive as timezone-aware UTC). Afterwards each id sequence is moved past the
  highest copied id, so new rows never collide.
- Append-only history is copied as is; nothing is updated or deleted on either side.
- Refuses to write into a table that already has rows. ``--resume`` skips tables whose row count
  already equals the source (a rerun after a dropped connection) and still refuses partial ones.
- The old file logs (data/llm_usage.jsonl, data/odds_api_usage.jsonl) are merged into the
  source's tables first (rows matched by key, so nothing is imported twice).
- ``--dry-run`` writes nothing anywhere.
- Ends by comparing row counts table by table; any difference exits with status 1.
"""

from __future__ import annotations

import argparse
import os
import sys

from dotenv import load_dotenv
from sqlalchemy import Engine, func, inspect, select, text

from oddsmaker.config import DATA_DIR, REPO_ROOT, get_settings, normalize_database_url
from oddsmaker.db.models import Base
from oddsmaker.db.schema import create_all
from oddsmaker.db.session import get_engine
from oddsmaker.db.state import import_usage_logs

# Parents before children (foreign keys).
TABLE_ORDER = ("teams", "team_aliases", "matches", "match_xg", "odds_snapshots", "lineups",
               "injuries", "predictions", "news_holds", "picks", "llm_usage", "odds_api_usage",
               "job_state")
CHUNK = 2000


def count(engine: Engine, table: str) -> int:
    if table not in inspect(engine).get_table_names():
        return 0
    t = Base.metadata.tables[table]
    with engine.connect() as c:
        return int(c.execute(select(func.count()).select_from(t)).scalar() or 0)


def copy_table(src: Engine, dst: Engine, table: str, chunk: int = CHUNK) -> int:
    t = Base.metadata.tables[table]
    pk = list(t.primary_key.columns)
    n = 0
    with src.connect() as sc, dst.begin() as dc:
        rows = sc.execute(select(t).order_by(*pk)).mappings()
        batch = []
        for r in rows:
            batch.append(dict(r))
            if len(batch) >= chunk:
                dc.execute(t.insert(), batch)
                n += len(batch)
                batch = []
        if batch:
            dc.execute(t.insert(), batch)
            n += len(batch)
    return n


def reset_sequences(dst: Engine) -> list[str]:
    """Postgres: move each serial id sequence past the copied ids."""
    if dst.dialect.name != "postgresql":
        return []
    done = []
    with dst.begin() as c:
        for table in TABLE_ORDER:
            t = Base.metadata.tables[table]
            if "id" not in t.c or not t.c.id.autoincrement or t.c.id.type.python_type is not int:
                continue
            seq = c.execute(text("SELECT pg_get_serial_sequence(:t, 'id')"), {"t": table}).scalar()
            if seq:
                top = f"(SELECT MAX(id) FROM {table})"
                c.execute(text(f"SELECT setval('{seq}', COALESCE({top}, 1), {top} IS NOT NULL)"))
                done.append(table)
    return done


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Copy the SQLite history into Postgres (once).")
    parser.add_argument("--source", default=None,
                        help="source URL (default: DATABASE_URL from .env, normally SQLite)")
    parser.add_argument("--target-env", default="SUPABASE_DATABASE_URL",
                        help="environment variable (or .env entry) holding the target URL")
    parser.add_argument("--resume", action="store_true",
                        help="skip tables already fully copied (same row count)")
    parser.add_argument("--dry-run", action="store_true", help="show counts; write nothing")
    args = parser.parse_args(argv)

    load_dotenv(REPO_ROOT / ".env")
    raw_target = os.getenv(args.target_env)
    if not raw_target:
        print(f"{args.target_env} is not set (put the Supabase URL in .env under that name)")
        return 2
    src = get_engine(args.source or get_settings().database_url)
    dst = get_engine(normalize_database_url(raw_target))
    if src.url == dst.url:
        print("source and target are the same database; nothing to do")
        return 2
    print(f"source: {src.url.render_as_string(hide_password=True)}")
    print(f"target: {dst.dialect.name} at {dst.url.host or dst.url.database} (password hidden)")

    if not args.dry_run:  # a dry run writes nothing, not even to the source
        create_all(src)  # adds the Phase 6 tables locally too, so they can be copied
        merged = import_usage_logs(src, DATA_DIR / "llm_usage.jsonl",
                                   DATA_DIR / "odds_api_usage.jsonl")
        print(f"usage logs merged into the source: {merged}")
    plan = []
    for table in TABLE_ORDER:
        n_src = count(src, table)
        n_dst = count(dst, table)
        if n_dst and not (args.resume and n_dst == n_src):
            print(f"REFUSED: target table {table} already has {n_dst} rows "
                  f"(source {n_src}); use --resume only after an interrupted copy")
            return 1
        plan.append((table, n_src, n_dst))
    for table, n_src, n_dst in plan:
        print(f"  {table:<16} source {n_src:>7}  target {n_dst:>7}"
              + ("  (already copied)" if n_dst else ""))
    if args.dry_run:
        print("[dry-run] nothing written")
        return 0

    create_all(dst)
    for table, _n_src, n_dst in plan:
        if n_dst:
            continue
        n = copy_table(src, dst, table)
        print(f"copied {table}: {n} rows")
    print(f"sequences reset: {reset_sequences(dst)}")

    bad = [(t, count(src, t), count(dst, t)) for t in TABLE_ORDER if count(src, t) != count(dst, t)]
    if bad:
        print(f"ROW COUNTS DIFFER: {bad}")
        return 1
    print(f"done: all {len(TABLE_ORDER)} tables match the source row counts")
    return 0


if __name__ == "__main__":
    sys.exit(main())
