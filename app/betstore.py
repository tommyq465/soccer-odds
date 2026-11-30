"""Writes for the "My bets" page: the one table the website writes (my_bets), through its own
database role that can read and write only that table (docs/site.md, exception 2026-11-30).

Every statement is filtered by ``viewer``, so a bet can only be read, changed or deleted by the
viewer who logged it. No Streamlit here (tested in tests/test_my_bets.py).
"""

from __future__ import annotations

from datetime import datetime, timedelta

import pandas as pd
from sqlalchemy import Engine, delete, insert, select, update

from oddsmaker.db.models import MyBet
from oddsmaker.pricing.my_bets import OUTCOMES, check_stake

OWNER = "owner"  # one bettor (owner decision 2026-11-30)
CLOCK_SLACK = timedelta(minutes=2)  # a "placed at" this far ahead of the server clock is fine
T = MyBet.__table__
COLUMNS = ("id", "match_id", "outcome", "bookmaker", "price", "stake", "placed_at",
           "created_at", "updated_at")


def _clean(match_id: int, outcome: str, bookmaker: str, price: float, stake: float,
           placed_at: datetime, now: datetime, books: tuple[str, ...]) -> dict:
    if outcome not in OUTCOMES:
        raise ValueError("Pick home, draw or away.")
    if bookmaker not in books:
        raise ValueError("Pick one of the listed books.")
    if not price or price <= 1:
        raise ValueError("Decimal odds must be above 1.00.")
    if placed_at.tzinfo is None:
        raise ValueError("placed_at must be timezone-aware")
    if placed_at > now + CLOCK_SLACK:
        raise ValueError("The time placed cannot be in the future.")
    return {"match_id": int(match_id), "outcome": outcome, "bookmaker": bookmaker,
            "price": float(price), "stake": check_stake(stake), "placed_at": placed_at}


def list_bets(engine: Engine, viewer: str) -> pd.DataFrame:
    with engine.connect() as conn:
        res = conn.execute(select(*(T.c[c] for c in COLUMNS)).where(T.c.viewer == viewer)
                           .order_by(T.c.placed_at.desc(), T.c.id.desc()))
        df = pd.DataFrame(res.fetchall(), columns=list(COLUMNS))
    for c in ("placed_at", "created_at", "updated_at"):
        df[c] = pd.to_datetime(df[c], utc=True)
    return df


def add_bet(engine: Engine, viewer: str, *, match_id: int, outcome: str, bookmaker: str,
            price: float, stake: float, placed_at: datetime, now: datetime,
            books: tuple[str, ...]) -> int:
    row = _clean(match_id, outcome, bookmaker, price, stake, placed_at, now, books)
    with engine.begin() as conn:
        res = conn.execute(insert(T).values(viewer=viewer, created_at=now, updated_at=now,
                                            **row).returning(T.c.id))
        return int(res.scalar_one())


def update_bet(engine: Engine, viewer: str, bet_id: int, *, match_id: int, outcome: str,
               bookmaker: str, price: float, stake: float, placed_at: datetime, now: datetime,
               books: tuple[str, ...]) -> bool:
    row = _clean(match_id, outcome, bookmaker, price, stake, placed_at, now, books)
    with engine.begin() as conn:
        res = conn.execute(update(T).where(T.c.id == int(bet_id), T.c.viewer == viewer)
                           .values(updated_at=now, **row))
        return res.rowcount == 1


def delete_bet(engine: Engine, viewer: str, bet_id: int) -> bool:
    with engine.begin() as conn:
        res = conn.execute(delete(T).where(T.c.id == int(bet_id), T.c.viewer == viewer))
        return res.rowcount == 1
