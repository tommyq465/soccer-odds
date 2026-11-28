"""Website (Phase 7): database reads in app/webdata.py and a smoke run of every page."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pandas as pd
import pytest

import webdata
from oddsmaker.db.models import (
    Injury,
    Match,
    NewsHold,
    OddsSnapshot,
    Pick,
    PickExplanation,
    Prediction,
    Team,
)
from oddsmaker.db.schema import create_all
from oddsmaker.db.session import get_engine, session_scope

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
FPL_URL = "https://fantasy.premierleague.com/api/bootstrap-static/"
PREVIEW = "https://www.sportsmole.co.uk/football/arsenal/preview/arsenal-vs-chelsea_1.html"
CREDITS = {"fpl": ("FPL", "https://fantasy.premierleague.com/"),
           "team_news": ("Sports Mole", "https://www.sportsmole.co.uk/"),
           "espn": ("ESPN", "https://www.espn.com/soccer/")}


def _snap(mid, book, taken, h, d, a, source="odds_api", **kw):
    return OddsSnapshot(match_id=mid, source=source, bookmaker=book, kind="opening",
                        taken_at=taken, home=h, draw=d, away=a, **kw)


def _pred(mid, created, ph, pd_, pa, sharp_taken=None):
    return Prediction(match_id=mid, created_at=created, model_version="blend-v1:x:w=0",
                      p_model_h=0.4, p_model_d=0.3, p_model_a=0.3, p_sharp_h=ph, p_sharp_d=pd_,
                      p_sharp_a=pa, p_final_h=ph, p_final_d=pd_, p_final_a=pa,
                      sharp_source="odds_api:pinnacle", sharp_taken_at=sharp_taken or created)


def _inj(team, player, status, taken, source="fpl", applied=True, url=FPL_URL, **kw):
    return Injury(team_id=team, player=player, status=status, taken_at=taken, source=source,
                  applied=applied, source_url=url, **kw)


def build(engine, now: datetime) -> dict:
    """Two upcoming EPL matches (one with a value bet, one with a held bet) and one finished
    match after the freeze with repeated picks."""
    kick = now + timedelta(days=2)
    pull1, pull2 = now - timedelta(hours=6), now - timedelta(minutes=30)
    with session_scope(engine) as s:
        s.add_all([Team(id=t, name=n, league="EPL") for t, n in (
            ("arsenal", "Arsenal"), ("chelsea", "Chelsea"), ("everton", "Everton"),
            ("fulham", "Fulham"))])
        s.flush()
        m1 = Match(league="EPL", season="2627", kickoff_utc=kick, home_id="arsenal",
                   away_id="chelsea", status="scheduled")
        m2 = Match(league="EPL", season="2627", kickoff_utc=kick + timedelta(hours=3),
                   home_id="everton", away_id="fulham", status="scheduled")
        m3 = Match(league="EPL", season="2526", kickoff_utc=now - timedelta(days=3),
                   home_id="fulham", away_id="arsenal", status="finished", home_goals=0,
                   away_goals=2)
        s.add_all([m1, m2, m3])
        s.flush()
        s.add_all([
            # older pull: FanDuel paid more then, but only the latest pull counts
            _snap(m1.id, "fanduel", pull1, 2.60, 3.40, 3.00),
            _snap(m1.id, "pinnacle", pull2, 2.30, 3.50, 3.30),
            _snap(m1.id, "draftkings", pull2, 2.25, 3.60, 3.10),
            _snap(m1.id, "fanduel", pull2, 2.50, 3.40, 3.00),
            # out of the overround bounds (sums to 0.75): dropped, never a best price
            _snap(m1.id, "betmgm", pull2, 5.0, 5.0, 4.0),
            _snap(m1.id, "kalshi", pull2, 2.27, 3.45, 3.40, source="kalshi",
                  spread_home=0.01, spread_draw=0.01, spread_away=0.01),
            _snap(m2.id, "pinnacle", pull2, 2.0, 3.6, 4.0),
            _snap(m2.id, "fanduel", pull2, 2.2, 3.4, 3.8),
        ])
        old = _pred(m1.id, pull1, 0.40, 0.29, 0.31)
        p1 = _pred(m1.id, pull2, 0.42, 0.28, 0.30)
        p2 = _pred(m2.id, pull2, 0.48, 0.27, 0.25)
        before = _pred(m3.id, datetime(2026, 11, 10, tzinfo=UTC), 0.3, 0.3, 0.4)
        a1 = _pred(m3.id, now - timedelta(days=4), 0.25, 0.30, 0.45)
        a2 = _pred(m3.id, now - timedelta(days=3, hours=2), 0.24, 0.30, 0.46)
        s.add_all([old, p1, p2, before, a1, a2])
        s.flush()
        bet = Pick(prediction_id=p1.id, outcome="H", bookmaker="fanduel", price=2.50,
                   ev=0.42 * 2.50 - 1, stake_frac=0.0123, sharp_source="odds_api:pinnacle",
                   sharp_taken_at=pull2, p_sharp=0.42)
        held = Pick(prediction_id=p2.id, outcome="H", bookmaker="fanduel", price=2.2,
                    ev=0.48 * 2.2 - 1, stake_frac=0.015, sharp_source="odds_api:pinnacle",
                    sharp_taken_at=pull2, p_sharp=0.48)
        s.add_all([bet, held,
                   Pick(prediction_id=before.id, outcome="A", bookmaker="fanduel", price=2.6,
                        ev=0.04, stake_frac=0.01, result="win"),
                   Pick(prediction_id=a1.id, outcome="A", bookmaker="draftkings", price=2.4,
                        ev=0.08, stake_frac=0.02, result="win", clv=0.05, closing_price=2.2),
                   Pick(prediction_id=a2.id, outcome="A", bookmaker="draftkings", price=2.3,
                        ev=0.058, stake_frac=0.015, result="win", clv=0.0,
                        closing_price=2.2)])
        s.flush()
        s.add(PickExplanation(pick_id=bet.id, sentence="FanDuel has Arsenal at +145.",
                              model="test", created_at=now))
        # news after the held pick's sharp price: holds it
        s.add(NewsHold(match_id=m2.id, team_id="everton", player="Jordan Pickford",
                       trigger="status_change", event_at=pull2 + timedelta(minutes=10),
                       held_outcomes="H", created_at=pull2 + timedelta(minutes=15)))
        # news older than the value bet's sharp price: does not hold it
        s.add(NewsHold(match_id=m1.id, team_id="arsenal", player="Bukayo Saka",
                       trigger="status_change", event_at=pull1, held_outcomes="H",
                       created_at=pull1, released_at=pull2, release_sharp_taken_at=pull2))
        s.add_all([
            _inj("arsenal", "Bukayo Saka", "out", now - timedelta(days=5), importance="key",
                 reason="Hamstring"),
            _inj("arsenal", "B. Saka", "doubtful", now - timedelta(days=1), source="team_news",
                 url=PREVIEW, reason="Hamstring", expected_return="early December"),
            _inj("arsenal", "Martin Odegaard", "out", now - timedelta(days=1),
                 source="team_news", url=PREVIEW, applied=False),  # unverified: never shown
            _inj("arsenal", "Ben White", "out", now - timedelta(days=20), source="team_news",
                 url=PREVIEW),  # too old for a change-log source
            _inj("arsenal", "Declan Rice", "out", now - timedelta(days=3)),
            _inj("arsenal", "Declan Rice", "available", now - timedelta(days=1)),
            _inj("arsenal", "Kai Havertz", "out", now - timedelta(days=2), source=None),
            _inj("chelsea", "Cole Palmer", "doubtful", now - timedelta(hours=1)),
        ])
        return {"m1": m1.id, "m2": m2.id, "m3": m3.id, "kick": kick}


@pytest.fixture
def engine(tmp_path):
    eng = get_engine(f"sqlite:///{(tmp_path / 'site.db').as_posix()}")
    create_all(eng)
    return eng


@pytest.fixture
def board(engine):
    ids = build(engine, NOW)
    return webdata.load_board(engine, NOW), ids


def test_best_price_uses_latest_pull_of_indiana_books_only(board):
    b, ids = board
    best = webdata.best_prices(b, ids["m1"])
    # latest pull only (FanDuel's older 2.60 is gone), Pinnacle/Kalshi never a best price,
    # the out-of-bounds BetMGM row dropped
    assert best["H"] == (2.50, "fanduel")
    assert best["D"] == (3.60, "draftkings")
    assert best["A"] == (3.10, "draftkings")
    books = set(webdata.all_book_prices(b, ids["m1"])["book"])
    assert "Pinnacle (sharp, not offered in Indiana)" in books
    assert "Kalshi (exchange midpoint)" in books and not any("BetMGM" in x for x in books)


def test_current_value_bets_exclude_held_picks(board):
    b, ids = board
    bets = webdata.current_value_bets(b)
    assert bets["match_id"].tolist() == [ids["m1"]]
    r = bets.iloc[0]
    assert r["pick"] == "Arsenal to win" and r["book"] == "FanDuel"
    assert r["p_fair"] == pytest.approx(0.42)
    assert r["explanation"] == "FanDuel has Arsenal at +145."
    assert webdata.held_outcomes(b, ids["m2"]) == {"H"}
    assert webdata.held_outcomes(b, ids["m1"]) == set()  # old news, released hold


def test_match_card_rows_and_tags(board):
    b, ids = board
    m = b.matches.set_index("id").loc[ids["m1"]].copy()
    m["id"] = ids["m1"]
    rows = {r.outcome: r for r in webdata.match_card(b, m, 0.03)}
    assert rows["H"].edge == pytest.approx(0.42 * 2.50 - 1)
    assert rows["H"].value_tag and rows["H"].is_pick and not rows["H"].held
    assert not rows["D"].value_tag  # 0.28 * 3.60 - 1 = +0.8%
    m2 = b.matches.set_index("id").loc[ids["m2"]].copy()
    m2["id"] = ids["m2"]
    h = webdata.match_card(b, m2, 0.03)[0]
    assert h.held and h.value_tag and not h.is_pick


def test_line_history_has_books_and_our_fair_odds(board):
    b, ids = board
    h = webdata.line_history(b, ids["m1"], "H")
    assert set(h["line"]) == {"FanDuel", "DraftKings", "Pinnacle", "Kalshi", "Our fair odds"}
    fair = h[h["line"] == "Our fair odds"]["decimal"].tolist()
    assert fair == pytest.approx([1 / 0.40, 1 / 0.42])


def test_injuries_as_of_kickoff_by_team_shown_records_only(board):
    b, ids = board
    rows = webdata.injuries_as_of(b.injuries, "arsenal", ids["kick"], CREDITS)
    by = {r["player"]: r for r in rows}
    # Saka: FPL and Sports Mole merged, FPL's status wins, both credited (preview linked)
    assert set(by) == {"Bukayo Saka", "Kai Havertz"}
    assert by["Bukayo Saka"]["status"] == "out" and by["Bukayo Saka"]["importance"] == "key"
    assert by["Bukayo Saka"]["credits"] == [CREDITS["fpl"], ("Sports Mole", PREVIEW)]
    assert by["Kai Havertz"]["credits"] == [CREDITS["fpl"]]  # legacy NULL-source FPL row
    # as of an earlier time: Rice was still out, the Sports Mole record did not exist yet
    early = webdata.injuries_as_of(b.injuries, "arsenal", NOW - timedelta(days=2), CREDITS)
    assert {r["player"] for r in early} == {"Bukayo Saka", "Declan Rice", "Kai Havertz"}
    assert all(r["credits"] == [CREDITS["fpl"]] for r in early)


def test_injuries_after_the_cutoff_are_not_shown(engine):
    build(engine, NOW)
    b = webdata.load_board(engine, NOW - timedelta(hours=2))  # before Palmer's record
    assert webdata.injuries_as_of(b.injuries, "chelsea", NOW, CREDITS) == []


def test_track_record_counts_each_pick_once_and_only_after_the_freeze(engine):
    build(engine, NOW)
    tr = webdata.load_track_record(engine)
    assert tr.made == 3  # the earliest post-freeze Fulham-Arsenal pick plus the two open ones
    assert (tr.settled, tr.wins, tr.pending) == (1, 1, 2)
    assert tr.flat_roi == pytest.approx(1.4)  # the first pick, at 2.40
    assert tr.kelly_roi == pytest.approx(1.4)
    assert (tr.clv_mean, tr.clv_n) == (pytest.approx(0.05), 1)
    assert (tr.beat_close, tr.beat_close_n) == (1.0, 1)
    assert tr.fair_matches == 1 and tr.fair_calibration["n"].sum() == 3
    assert tr.pick_calibration["n"].sum() == 1


def test_empty_database_gives_empty_pages(engine):
    b = webdata.load_board(engine, NOW)
    assert webdata.current_value_bets(b).empty
    tr = webdata.load_track_record(engine)
    assert tr.made == 0 and tr.flat_roi is None and tr.fair_calibration.empty


def test_held_rule_without_a_sharp_time_holds_on_any_news():
    holds = pd.DataFrame({"match_id": [1], "event_at": [pd.Timestamp(NOW)]})
    assert webdata.is_held(1, None, holds)
    assert not webdata.is_held(2, None, holds)
    assert not webdata.is_held(1, NOW + timedelta(minutes=1), holds)


def test_credits_come_from_news_sources_config():
    c = webdata.load_credits()
    assert c["team_news"][0] == "Sports Mole" and c["espn"][0] == "ESPN"
    assert c["fpl"] == webdata.FPL_CREDIT


def test_every_page_renders_with_footer(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    url = f"sqlite:///{(tmp_path / 'app.db').as_posix()}"
    eng = get_engine(url)
    create_all(eng)
    build(eng, datetime.now(UTC))
    monkeypatch.setenv("ODDSMAKER_SITE_DATABASE_URL", url)
    at = AppTest.from_file("../app/streamlit_app.py", default_timeout=60).run()
    for page in ("views/value_bets.py", "views/matches.py", "views/track_record.py",
                 "views/how_it_works.py"):
        at.switch_page(page).run()
        assert not at.exception, (page, at.exception)
        footer = " ".join(m.value for m in at.markdown)  # full-contrast HTML footer
        assert "1-800-GAMBLER" in footer and "21+" in footer
        assert "For information only, not betting advice" in footer
        assert ('Football data provided by the <a href="https://www.football-data.org/"'
                in footer and "Football-Data.org API</a>" in footer)
