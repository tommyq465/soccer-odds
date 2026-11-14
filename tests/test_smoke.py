from datetime import UTC, datetime

from sqlalchemy import select

import oddsmaker
from oddsmaker.config import LEAGUES
from oddsmaker.db.models import Match, Team
from oddsmaker.db.schema import create_all
from oddsmaker.db.session import get_engine, session_scope

CORE_TABLES = {
    "teams", "team_aliases", "matches", "match_xg", "odds_snapshots",
    "injuries", "predictions", "picks",
}


def test_package_imports():
    assert oddsmaker.__version__


def test_league_map():
    assert set(LEAGUES) == {"EPL", "LALIGA", "BUN", "SERIEA", "LIGUE1"}
    epl = LEAGUES["EPL"]
    assert (epl.fdcouk, epl.odds_api, epl.fdorg, epl.espn) == ("E0", "soccer_epl", "PL", "eng.1")


def test_create_schema_and_roundtrip(tmp_path):
    engine = get_engine(f"sqlite:///{(tmp_path / 'test.db').as_posix()}")
    assert CORE_TABLES <= set(create_all(engine))

    kickoff = datetime(2026, 11, 14, 15, 0, tzinfo=UTC)
    with session_scope(engine) as s:
        s.add_all([Team(id="arsenal", name="Arsenal", league="EPL"),
                   Team(id="chelsea", name="Chelsea", league="EPL")])
        s.flush()
        s.add(Match(league="EPL", season="2627", kickoff_utc=kickoff,
                    home_id="arsenal", away_id="chelsea"))

    with session_scope(engine) as s:
        m = s.scalars(select(Match)).one()
        assert (m.home_id, m.away_id, m.status) == ("arsenal", "chelsea", "scheduled")
        assert m.kickoff_utc == kickoff
