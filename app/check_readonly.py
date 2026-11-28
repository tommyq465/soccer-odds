"""Check the website's database role: it can read and cannot write.

Run from the repo root after filling in .streamlit/secrets.toml (gitignored):
    python app/check_readonly.py

Reads `[database] url` from .streamlit/secrets.toml and prints only row counts and pass/fail
lines: never the URL, user, host or password. The write test runs inside a transaction that is
always rolled back, so nothing is written even if the role were wrongly allowed to write.
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sqlalchemy import create_engine, text  # noqa: E402

from oddsmaker.config import normalize_database_url  # noqa: E402

TABLES = ("matches", "predictions", "picks", "odds_snapshots", "injuries", "news_holds", "teams")


def main() -> int:
    secrets = ROOT / ".streamlit" / "secrets.toml"
    try:
        url = tomllib.loads(secrets.read_text(encoding="utf-8"))["database"]["url"]
    except (FileNotFoundError, KeyError, tomllib.TOMLDecodeError):
        print(f"FAIL: no [database] url in {secrets.relative_to(ROOT)}")
        return 1
    url = normalize_database_url(url)
    if not url.startswith("postgresql+psycopg"):
        print("FAIL: the site URL is not a Postgres URL")
        return 1
    engine = create_engine(url, connect_args={"prepare_threshold": None, "connect_timeout": 10})
    ok = True
    try:
        with engine.connect() as conn:
            user = conn.execute(text("select current_user")).scalar()
            print(f"connected as a role named {'postgres' if user == 'postgres' else 'other'}")
            if user == "postgres":
                print("FAIL: this is the admin role; use the read-only site_reader role")
                ok = False
            for t in TABLES:
                n = conn.execute(text(f"select count(*) from {t}")).scalar()
                print(f"read ok: {t} ({n} rows)")
            conn.rollback()
    except Exception as exc:  # report the kind of error only, never the connection string
        print(f"FAIL: could not read ({type(exc).__name__}: "
              f"{getattr(getattr(exc, 'orig', None), 'sqlstate', '') or 'see Supabase logs'})")
        return 1
    try:
        with engine.connect() as conn:
            trans = conn.begin()
            try:
                conn.execute(text("set transaction read write"))
                conn.execute(text("insert into job_state (key, value, updated_at) "
                                  "values ('site_write_test', '{}', now())"))
                print("FAIL: the role was able to write (rolled back); check its GRANTs")
                ok = False
            except Exception as exc:
                state = getattr(getattr(exc, "orig", None), "sqlstate", "")
                # 42501 = insufficient_privilege, 25006 = read_only_sql_transaction
                print(f"write refused as expected (sqlstate {state})")
            finally:
                trans.rollback()
    except Exception as exc:  # connection trouble: the kind of error only, never the URL
        print(f"FAIL: could not run the write test ({type(exc).__name__})")
        return 1
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
