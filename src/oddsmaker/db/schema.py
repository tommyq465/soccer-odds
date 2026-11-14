"""Create the database schema. Run: oddsmaker-init-db [--database-url URL]."""

from __future__ import annotations

import argparse

from sqlalchemy import Engine, inspect

from oddsmaker.db.models import Base
from oddsmaker.db.session import get_engine


def create_all(engine: Engine) -> list[str]:
    """Create any missing tables (idempotent) and return all table names."""
    Base.metadata.create_all(engine)
    return sorted(inspect(engine).get_table_names())


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Create the oddsmaker database tables.")
    parser.add_argument("--database-url", help="Override DATABASE_URL from .env")
    args = parser.parse_args(argv)

    engine = get_engine(args.database_url)
    tables = create_all(engine)
    print(f"Database: {engine.url.render_as_string(hide_password=True)}")
    print(f"Tables ({len(tables)}): {', '.join(tables)}")


if __name__ == "__main__":
    main()
