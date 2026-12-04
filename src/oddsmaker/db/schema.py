"""Create the database schema. Run: oddsmaker-init-db [--database-url URL]."""

from __future__ import annotations

import argparse

from sqlalchemy import Engine, inspect, text

from oddsmaker.db.models import Base
from oddsmaker.db.session import get_engine

# Nullable columns added after a table first shipped: (table, column). create_all never alters
# existing tables, so these are added here, with the SQL type taken from the model for the
# engine's dialect. Additive only; no data is rewritten.
ADDED_COLUMNS = (
    ("odds_snapshots", "spread_home"),  # Phase 4 (user-approved 2026-11-19)
    ("odds_snapshots", "spread_draw"),
    ("odds_snapshots", "spread_away"),
    ("predictions", "sharp_source"),  # Phase 4 (user decision 2026-11-19: "as of" on the site)
    ("predictions", "sharp_taken_at"),
    ("picks", "sharp_source"),  # Phase 4 (user decision 2026-11-19: recompute picks from the DB)
    ("picks", "sharp_taken_at"),
    ("picks", "p_sharp"),
    ("injuries", "expected_return"),  # Phase 5 (user-approved 2026-11-19)
    ("injuries", "source"),
    # Component model probabilities, display only (user-approved 2026-11-28)
    *(("predictions", f"p_{m}_{o}") for m in ("elo", "dc") for o in "hda"),
    ("picks", "rules_version"),  # pricing rules version v1/v2 (user-approved 2026-12-04)
)


def add_missing_columns(engine: Engine) -> list[str]:
    insp = inspect(engine)
    tables = set(insp.get_table_names())
    added = []
    with engine.begin() as conn:
        for table, column in ADDED_COLUMNS:
            if table not in tables:
                continue
            if column not in {c["name"] for c in insp.get_columns(table)}:
                sql_type = Base.metadata.tables[table].c[column].type.compile(engine.dialect)
                conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {column} {sql_type}"))
                added.append(f"{table}.{column}")
    return added


def create_all(engine: Engine) -> list[str]:
    """Create any missing tables and columns (idempotent) and return all table names."""
    Base.metadata.create_all(engine)
    add_missing_columns(engine)
    return sorted(inspect(engine).get_table_names())


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Create the oddsmaker database tables.")
    parser.add_argument("--database-url", help="Override DATABASE_URL from .env")
    parser.add_argument("--import-usage-logs", action="store_true",
                        help="copy data/llm_usage.jsonl and data/odds_api_usage.jsonl into their "
                             "tables (only into empty tables)")
    args = parser.parse_args(argv)

    engine = get_engine(args.database_url)
    tables = create_all(engine)
    print(f"Database: {engine.url.render_as_string(hide_password=True)}")
    print(f"Tables ({len(tables)}): {', '.join(tables)}")
    if args.import_usage_logs:
        from oddsmaker.config import DATA_DIR
        from oddsmaker.db.state import import_usage_logs

        n = import_usage_logs(engine, DATA_DIR / "llm_usage.jsonl",
                              DATA_DIR / "odds_api_usage.jsonl")
        print(f"Imported usage log rows: {n}")


if __name__ == "__main__":
    main()
