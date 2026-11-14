from datetime import UTC, date, datetime

import pandas as pd
import pytest
from sqlalchemy import func, select

from oddsmaker.config import current_season, seasons_between
from oddsmaker.db.append_only import insert_odds_snapshots
from oddsmaker.db.models import Match, OddsSnapshot
from oddsmaker.db.schema import create_all
from oddsmaker.db.session import get_engine, session_scope
from oddsmaker.ingest import football_data_uk as fd
from oddsmaker.ingest.common import upsert_matches
from oddsmaker.teams import TeamDef, TeamResolver, load_team_config, sync_teams

TEAMS = [
    TeamDef("arsenal", "Arsenal", "EPL", {"fdcouk": ("Arsenal",)}),
    TeamDef("manchester-united", "Manchester United", "EPL", {"fdcouk": ("Man United",)}),
]

CSV_NEW = (
    "﻿Div,Date,Time,HomeTeam,AwayTeam,FTHG,FTAG,PSH,PSD,PSA,PSCH,PSCD,PSCA,"
    "MaxH,MaxD,MaxA,MaxCH,MaxCD,MaxCA,B365H,B365D,B365A,HxG,AxG,HS,AS,HST,AST\n"
    "E0,16/08/2025,15:00,Arsenal,Man United,2,1,1.80,3.80,4.50,1.75,3.90,4.80,"
    "1.85,3.95,4.70,1.80,4.00,5.00,1.78,3.75,4.33,1.9,0.8,15,7,6,2\n"
    "E0,23/08/2025,17:30,Man United,Arsenal,0,0,,,,,,,2.9,3.5,2.6,,,,2.8,3.4,0.5,,,9,,3,\n"
)
CSV_OLD = (  # 2017/18 style: no Time, BetBrain max/avg
    "Div,Date,HomeTeam,AwayTeam,FTHG,FTAG,PSH,PSD,PSA,PSCH,PSCD,PSCA,BbMxH,BbMxD,BbMxA\n"
    "E0,12/08/17,Arsenal,Man United,4,3,1.5,4.5,7.0,1.5,4.6,7.2,1.55,4.7,7.5\n"
)


def test_seasons():
    assert current_season(date(2026, 11, 13)) == "2627"
    assert current_season(date(2026, 6, 30)) == "2526"
    assert seasons_between("1718", "1920") == ["1718", "1819", "1920"]


def test_team_config_loads_and_is_unique():
    teams = load_team_config()
    assert len({t.id for t in teams}) == len(teams) >= 150
    r = TeamResolver.from_config(teams)
    assert r.resolve("fdcouk", "Nott'm Forest", "EPL") == "nottingham-forest"
    assert r.resolve("fdcouk", "Paris SG", "LIGUE1") == "paris-saint-germain"


def test_resolver_prints_unmapped_instead_of_guessing():
    r = TeamResolver.from_config(TEAMS)
    assert r.resolve("fdcouk", "Man Utd", "EPL") is None  # close, but not an alias
    assert r.resolve("fdcouk", "Arsenal", "LALIGA") is None  # wrong league
    assert "Man Utd" in r.report_unmapped()


def test_kickoff_uk_time_to_utc():
    df = fd.read_csv(CSV_NEW.encode())
    ko = fd.kickoff_utc(df)
    assert ko.iloc[0] == pd.Timestamp("2025-08-16 14:00", tz="UTC")  # BST = UTC+1
    old = fd.kickoff_utc(fd.read_csv(CSV_OLD.encode()))
    assert old.iloc[0] == pd.Timestamp("2017-08-12 00:00", tz="UTC")  # no Time column


def test_parse_maps_columns_and_skips_bad_odds():
    m, o, x = fd.parse(fd.read_csv(CSV_NEW.encode()), "EPL", "2526",
                       TeamResolver.from_config(TEAMS))
    assert [r["status"] for r in m] == ["finished", "finished"]
    assert [(r["home_shots"], r["away_shots"], r["home_sot"], r["away_sot"]) for r in m] == [
        (15, 7, 6, 2), (9, None, 3, None)]
    got = {(r["key"][2], r["bookmaker"], r["kind"]): (r["home"], r["taken_at"]) for r in o}
    ko = datetime(2025, 8, 16, 14, 0, tzinfo=UTC)
    assert got[("arsenal", "pinnacle", "closing")] == (1.75, ko)
    assert got[("arsenal", "pinnacle", "pre_close")][1] == ko - fd.PRE_CLOSE_LEAD
    assert ("arsenal", "market_max", "closing") in got
    # Row 2: Pinnacle empty -> no row; B365 has an impossible 0.5 -> skipped.
    assert ("manchester-united", "pinnacle", "pre_close") not in got
    assert ("manchester-united", "bet365", "pre_close") not in got
    assert ("manchester-united", "market_max", "pre_close") in got
    assert x == [{"key": ("EPL", "2526", "arsenal", "manchester-united"), "source": "fdcouk",
                  "home_xg": 1.9, "away_xg": 0.8}]


def test_parse_old_season_uses_betbrain_max():
    _, o, _ = fd.parse(fd.read_csv(CSV_OLD.encode()), "EPL", "1718",
                       TeamResolver.from_config(TEAMS))
    assert {(r["bookmaker"], r["kind"]) for r in o} == {
        ("pinnacle", "pre_close"), ("pinnacle", "closing"), ("market_max", "pre_close")}


@pytest.fixture
def engine(tmp_path):
    eng = get_engine(f"sqlite:///{(tmp_path / 't.db').as_posix()}")
    create_all(eng)
    return eng


def test_write_is_idempotent(engine):
    m, o, _ = fd.parse(fd.read_csv(CSV_NEW.encode()), "EPL", "2526",
                       TeamResolver.from_config(TEAMS))
    for _ in range(2):
        with session_scope(engine) as s:
            sync_teams(s, TEAMS)
            ids = upsert_matches(s, m)
            insert_odds_snapshots(s, [{**r, "match_id": ids[r["key"]]} for r in o])
    with session_scope(engine) as s:
        assert s.scalar(select(func.count()).select_from(Match)) == 2
        assert s.scalar(select(func.count()).select_from(OddsSnapshot)) == len(o)
