"""Check the website's bets role: it can read and write my_bets and nothing else.

Run from the repo root after adding `[bets_database] url` to .streamlit/secrets.toml (gitignored):
    python app/check_bets_role.py

Prints only pass/fail lines and SQL error codes: never the URL, user, host or password. Nothing is
written: the insert uses a match id that does not exist, so the foreign key refuses it after the
privilege check has passed, and the update / delete match no rows; every transaction is rolled
back as well.
"""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from sqlalchemy import create_engine, text  # noqa: E402

from oddsmaker.config import normalize_database_url  # noqa: E402

DENIED = "42501"  # insufficient_privilege
FK_VIOLATION = "23503"  # the insert got past the privilege check

# (description, SQL, sqlstate expected: None = must succeed)
CHECKS = (
    ("read my_bets", "select count(*) from my_bets", None),
    ("insert into my_bets (refused by the foreign key, so nothing is written)",
     "insert into my_bets (viewer, match_id, outcome, bookmaker, price, stake, placed_at, "
     "created_at, updated_at) values ('role_check', -1, 'H', 'fanduel', 2.0, 1.0, now(), now(), "
     "now())", FK_VIOLATION),
    ("update my_bets", "update my_bets set stake = stake where false", None),
    ("delete from my_bets", "delete from my_bets where false", None),
    ("cannot read matches", "select count(*) from matches", DENIED),
    ("cannot read predictions", "select count(*) from predictions", DENIED),
    ("cannot write picks", "update picks set result = result where false", DENIED),
    ("cannot write job_state", "delete from job_state where false", DENIED),
)


def _state(exc: Exception) -> str:
    return getattr(getattr(exc, "orig", None), "sqlstate", "") or type(exc).__name__


def main() -> int:
    secrets = ROOT / ".streamlit" / "secrets.toml"
    try:
        url = tomllib.loads(secrets.read_text(encoding="utf-8"))["bets_database"]["url"]
    except (FileNotFoundError, KeyError, tomllib.TOMLDecodeError):
        print(f"FAIL: no [bets_database] url in {secrets.relative_to(ROOT)}")
        return 1
    url = normalize_database_url(url)
    if not url.startswith("postgresql+psycopg"):
        print("FAIL: the bets URL is not a Postgres URL")
        return 1
    engine = create_engine(url, connect_args={"prepare_threshold": None, "connect_timeout": 10})
    ok = True
    try:
        with engine.connect() as conn:
            user = conn.execute(text("select current_user")).scalar()
            conn.rollback()
    except Exception as exc:  # the kind of error only, never the connection string
        print(f"FAIL: could not connect ({_state(exc)})")
        return 1
    if user != "bets_writer":
        print("FAIL: connected as a role other than bets_writer")
        return 1
    print("connected as bets_writer")
    for desc, sql, expected in CHECKS:
        try:
            with engine.connect() as conn:
                trans = conn.begin()
                try:
                    conn.execute(text(sql))
                    got = None
                except Exception as exc:
                    got = _state(exc)
                finally:
                    trans.rollback()
        except Exception as exc:
            print(f"FAIL: {desc}: connection trouble ({type(exc).__name__})")
            return 1
        if got == expected:
            print(f"ok: {desc}" + (f" (sqlstate {got})" if got else ""))
        else:
            ok = False
            print(f"FAIL: {desc}: expected {expected or 'success'}, got {got or 'success'}")
    print("PASS" if ok else "FAIL")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
