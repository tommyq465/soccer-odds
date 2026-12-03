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


def test_pick_history_lists_every_pick_once_newest_first(engine):
    build(engine, NOW)
    h = webdata.load_pick_history(engine)
    # the pre-freeze pick too; Fulham-Arsenal away twice after the freeze counts once (2.40)
    assert len(h) == 4
    assert h["created_at"].is_monotonic_decreasing
    assert (h["created_at"] < webdata.FREEZE).sum() == 1
    fa = h[(h["created_at"] >= webdata.FREEZE) & (h["pick"] == "Arsenal to win")
           & h["result"].notna()]
    assert fa["price"].tolist() == [2.4]


def test_value_bets_page_has_collapsed_history(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    url = f"sqlite:///{(tmp_path / 'vb.db').as_posix()}"
    eng = get_engine(url)
    create_all(eng)
    build(eng, datetime.now(UTC))
    for env in ("ODDSMAKER_SITE_DATABASE_URL", "ODDSMAKER_SITE_BETS_URL",
                "ODDSMAKER_SITE_BETS_PASSPHRASE"):
        monkeypatch.delenv(env, raising=False)
    at = AppTest.from_file("../app/streamlit_app.py", default_timeout=60)
    at.secrets["database"] = {"url": url}  # never the real .streamlit/secrets.toml
    at.run()
    at.switch_page("views/value_bets.py").run()
    assert not at.exception
    [exp] = at.expander
    assert exp.label == "All past value bets (4)"
    assert len(exp.dataframe) == 1 and len(exp.dataframe[0].value) == 4
    assert any("before the pricing rules were frozen" in c.value for c in exp.caption)


def test_empty_database_gives_empty_pages(engine):
    b = webdata.load_board(engine, NOW)
    assert webdata.current_value_bets(b).empty
    tr = webdata.load_track_record(engine)
    assert tr.made == 0 and tr.flat_roi is None and tr.fair_calibration.empty
    assert webdata.load_pick_history(engine).empty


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
    for env in ("ODDSMAKER_SITE_BETS_URL", "ODDSMAKER_SITE_BETS_PASSPHRASE"):
        monkeypatch.delenv(env, raising=False)  # a developer's preview variables
    at = AppTest.from_file("../app/streamlit_app.py", default_timeout=60)
    # Explicit secrets: without them AppTest reads the real .streamlit/secrets.toml (Supabase)
    at.secrets["database"] = {"url": url}
    at.secrets["bets_database"] = {"url": url}
    at.run()
    for page in ("views/home.py", "views/value_bets.py", "views/matches.py",
                 "views/sportsbooks.py", "views/track_record.py", "views/my_bets.py",
                 "views/how_it_works.py"):
        at.switch_page(page).run()
        assert not at.exception, (page, at.exception)
        assert not at.error, (page, [e.value for e in at.error])  # caught page errors
        # full-contrast HTML footer (st.html)
        footer = " ".join(str(h.proto.body) for h in at.get("html"))
        assert "1-800-GAMBLER" in footer and "21+" in footer
        assert "For information only, not betting advice" in footer
        assert ('Football data provided by the <a href="https://www.football-data.org/"'
                in footer and "Football-Data.org API</a>" in footer)


# --- "Why this price" (fixed template, stored numbers only) -----------------------------------

def _card(b, mid) -> pd.Series:
    m = b.matches.set_index("id").loc[mid].copy()
    m["id"] = mid
    return m


def _past(home, away, days_ago, hg, ag, season="2627", status="finished"):
    return Match(league="EPL", season=season, kickoff_utc=NOW - timedelta(days=days_ago),
                 home_id=home, away_id=away, home_goals=hg, away_goals=ag, status=status)


def test_why_this_price_normal_match(engine):
    ids = build(engine, NOW)
    with session_scope(engine) as s:
        s.add_all([Team(id=t, name=t.title(), league="EPL") for t in ("spurs", "wolves")])
        s.flush()
        s.add_all([
            _past("arsenal", "spurs", 7, 2, 0), _past("wolves", "arsenal", 14, 1, 1),
            _past("arsenal", "wolves", 21, 3, 1),
            _past("everton", "arsenal", 400 - 1, 1, 0, season="2526"),  # in range, last season
            _past("chelsea", "spurs", 8, 0, 1), _past("wolves", "chelsea", 15, 1, 2),
            # an earlier Pinnacle price: the favorite's line shortened since
            _snap(ids["m1"], "pinnacle", NOW - timedelta(hours=6), 2.40, 3.40, 3.20),
            Prediction(match_id=ids["m1"], created_at=NOW - timedelta(minutes=10),
                       model_version="blend-v1:elo_dc_avg(dc-goals-v1+elo-v1):w=0",
                       p_model_h=0.36, p_model_d=0.30, p_model_a=0.34, p_sharp_h=0.42,
                       p_sharp_d=0.28, p_sharp_a=0.30, p_final_h=0.42, p_final_d=0.28,
                       p_final_a=0.30, sharp_source="odds_api:pinnacle",
                       sharp_taken_at=NOW - timedelta(minutes=30))])
    b = webdata.load_board(engine, NOW)
    out = webdata.why_this_price(b, _card(b, ids["m1"]), CREDITS)
    texts = [x.text for x in out]
    assert 3 <= len(out) <= 5
    assert [x.label for x in out] == ["Market", "Models", "Form", "Team news", "Line movement"]
    assert texts[0] == "Arsenal 42%, Chelsea 30%, draw 28% (Pinnacle, margin removed)"
    # same outcome order as the Market line
    assert texts[1] == ("Arsenal 36%, Chelsea 34%, draw 30% (average of Elo and Dixon-Coles); "
                        "leans towards Chelsea (34% against the market's 30%)")
    # team's goals first, latest first; home/away record counts this season only
    # (Fulham 0-2 Arsenal, 3 days ago, is the fixture's; the Everton match is the 6th, dropped)
    assert texts[2] == ("Arsenal W 2-0, W 2-0, D 1-1, W 3-1, L 0-1 (home this season W2 D0 L0)"
                        " · Chelsea L 0-1, W 2-1 (away this season W1 D0 L0)")
    assert texts[3] == ("Arsenal 2 out or doubtful (key: Bukayo Saka out) · Chelsea 1 out or "
                        "doubtful, none of them key")
    assert out[3].credits == [CREDITS["fpl"], ("Sports Mole", PREVIEW)]
    assert texts[4] == "Arsenal's Pinnacle price shortened from 2.40 to 2.30 since earlier today"
    # the page's odds format is used for prices
    am = webdata.why_this_price(b, _card(b, ids["m1"]), CREDITS,
                                lambda x: f"+{(x - 1) * 100:.0f}")
    assert am[-1].text.endswith("from +140 to +130 since earlier today")


def test_why_this_price_match_without_injuries(board):
    b, ids = board
    out = webdata.why_this_price(b, _card(b, ids["m2"]), CREDITS)
    news = next(x for x in out if x.label == "Team news")
    assert news.text == "Neither team has a player listed out or doubtful"
    assert news.credits == []
    # one Pinnacle price only: says so instead of inventing a movement
    assert out[-1].text == "None yet: one Pinnacle price so far"
    assert out[0].text.startswith("Everton 48%")
    assert out[1].text.startswith("Everton 40%")
    assert "average of Elo" not in out[1].text  # version without elo_dc_avg


def test_why_this_price_with_missing_results(engine):
    ids = build(engine, NOW)
    b = webdata.load_board(engine, NOW)
    # Everton: no past match at all; Fulham: one finished match, last season
    form = webdata.why_this_price(b, _card(b, ids["m2"]), CREDITS)[2].text
    assert form == ("Everton no recent results available · Fulham L 0-2 (no away result this "
                    "season yet)")
    # a kicked-off match without a score is reported, not skipped silently
    with session_scope(engine) as s:
        s.add(_past("fulham", "everton", 1, None, None, season="2627", status="scheduled"))
    b = webdata.load_board(engine, NOW)
    form = webdata.why_this_price(b, _card(b, ids["m2"]), CREDITS)[2].text
    assert form == ("Everton score not in yet (no home result this season yet) · Fulham score "
                    "not in yet, L 0-2 (no away result this season yet)")


def test_why_this_price_without_any_results_or_prediction(engine):
    ids = build(engine, NOW)
    b = webdata.load_board(engine, NOW)
    b.results = b.results.iloc[0:0]
    out = webdata.why_this_price(b, _card(b, ids["m1"]), CREDITS)
    assert out[2].text == "Not available for either team"
    b.latest = b.latest.drop(index=ids["m1"])
    assert webdata.why_this_price(b, _card(b, ids["m1"]), CREDITS) == []


def _component_pred(mid, elo, dc, created=NOW - timedelta(minutes=5)):
    return Prediction(match_id=mid, created_at=created,
                      model_version="blend-v1:elo_dc_avg(dc-goals-v1+elo-v1):w=0",
                      p_model_h=(elo[0] + dc[0]) / 2, p_model_d=(elo[1] + dc[1]) / 2,
                      p_model_a=(elo[2] + dc[2]) / 2, p_sharp_h=0.42, p_sharp_d=0.28,
                      p_sharp_a=0.30, p_final_h=0.42, p_final_d=0.28, p_final_a=0.30,
                      sharp_source="odds_api:pinnacle", sharp_taken_at=NOW - timedelta(minutes=30),
                      p_elo_h=elo[0], p_elo_d=elo[1], p_elo_a=elo[2], p_dc_h=dc[0],
                      p_dc_d=dc[1], p_dc_a=dc[2])


@pytest.mark.parametrize(("elo", "dc", "tail"), [
    ((0.43, 0.28, 0.29), (0.41, 0.29, 0.30), "; both in line with the market"),
    ((0.36, 0.28, 0.36), (0.37, 0.27, 0.36),
     "; both lean more towards Chelsea than the market"),
    ((0.43, 0.28, 0.29), (0.36, 0.34, 0.30),
     "; Elo agrees with the market, Dixon-Coles leans towards the draw"),
])
def test_why_this_price_names_elo_and_dixon_coles_when_stored(engine, elo, dc, tail):
    ids = build(engine, NOW)
    with session_scope(engine) as s:
        s.add(_component_pred(ids["m1"], elo, dc))
    b = webdata.load_board(engine, NOW)
    text = webdata.why_this_price(b, _card(b, ids["m1"]), CREDITS)[1].text
    pct = [f"{x * 100:.0f}%" for x in (*elo, *dc)]
    # Market order (Arsenal 42%, Chelsea 30%, draw 28%) for both models
    assert text == (f"Elo: Arsenal {pct[0]}, Chelsea {pct[2]}, draw {pct[1]} · Dixon-Coles: "
                    f"Arsenal {pct[3]}, Chelsea {pct[5]}, draw {pct[4]}" + tail)


def test_board_reads_a_database_without_the_component_columns(engine):
    """The read-only site cannot add columns: before the 2026-11-28 migration it still loads,
    and the model sentence falls back to the combined model."""
    from sqlalchemy import text

    ids = build(engine, NOW)
    with engine.begin() as conn:
        for m in ("elo", "dc"):
            for o in "hda":
                conn.execute(text(f"ALTER TABLE predictions DROP COLUMN p_{m}_{o}"))
    b = webdata.load_board(engine, NOW)
    assert "p_elo_h" not in b.predictions.columns
    assert webdata.why_this_price(b, _card(b, ids["m1"]), CREDITS)[1].text.startswith(
        "Arsenal 40%")


# --- page formatting --------------------------------------------------------------------------

def test_pct_shows_an_exact_zero_without_a_sign():
    import webui

    assert webui.pct(0.0) == "0.0%" and webui.pct(-0.0004) == "0.0%"
    assert webui.pct(0.041) == "+4.1%" and webui.pct(-0.086) == "-8.6%"
    assert webui.pct(None) == "–"


def test_md_escapes_markdown_characters():
    import webui

    assert webui.md(r"a\b*c_") == r"a\\b\*c\_"


def test_last_update_is_the_newest_prediction_or_snapshot(board):
    b, _ = board
    want = max(b.latest["created_at"].max(), b.snapshots["taken_at"].max())
    assert webdata.last_update(b) == want
    b.latest, b.snapshots = b.latest.iloc[0:0], b.snapshots.iloc[0:0]
    assert webdata.last_update(b) is None


# --- HTML snippets (app/webhtml.py) and the stylesheet ------------------------------------------

EVIL = '<script>alert("x")</script> & <img src=x onerror=alert(1)>'


def test_html_snippets_escape_database_text():
    """Team, player and book names and agent text come from the database (some scraped), so
    every snippet must escape them."""
    import webhtml

    chip = webhtml.Chip(label=EVIL, fair="+136", best="-222", book=EVIL, state="value",
                        marker=EVIL, fair_help=EVIL)
    out = [
        webhtml.match_card(EVIL, EVIL, EVIL, EVIL, [chip], note=EVIL),
        webhtml.bet_card(webhtml.BetCard(EVIL, EVIL, EVIL, EVIL, "+120", "+130", EVIL, "+4.1%",
                                         "1.0%", EVIL, explanation=EVIL)),
        webhtml.tiles([webhtml.Tile(EVIL, EVIL, EVIL, EVIL)]),
        webhtml.lines([(EVIL, EVIL, [(EVIL, "https://example.com/?a=1&b=<2>")], EVIL)]),
        webhtml.items([(EVIL, [(EVIL, None)])]),
        webhtml.quote(EVIL), webhtml.label(EVIL, EVIL), webhtml.empty(EVIL, EVIL),
        webhtml.notice(EVIL), webhtml.masthead(EVIL, EVIL),
        webhtml.prob_bar([(EVIL, 0.4), ("Draw", 0.3), (EVIL, 0.3)]), webhtml.day_heading(EVIL),
    ]
    for html_text in out:
        assert "<script" not in html_text and "<img" not in html_text
        assert "&lt;script&gt;" in html_text
    # a value bet chip is the solid one; negative odds get a true minus sign
    assert 'class="of-chip is-value"' in out[0] and "\u2212222" in out[0]


def test_html_links_only_http():
    import webhtml

    assert webhtml.link("x", "javascript:alert(1)") == "x"
    assert webhtml.link("FPL", "https://fantasy.premierleague.com/").startswith('<a href="https')


def test_stylesheet_has_no_angle_brackets():
    """Streamlit's sanitizer drops a whole <style> block whose text contains '<' + a letter,
    so one stray '<' in a comment silently unstyles the site."""
    from pathlib import Path

    css = (Path(__file__).resolve().parents[1] / "app" / "static" / "site.css").read_text(
        encoding="utf-8")
    assert "<" not in css


def test_motion_script_survives_the_sanitizer_and_stays_local():
    """The same sanitizer drops a <script> whose text has '<'; and the site calls no
    external APIs, so the entrance gate must not touch the network."""
    from pathlib import Path

    js = (Path(__file__).resolve().parents[1] / "app" / "static" / "motion.js").read_text(
        encoding="utf-8")
    assert "<" not in js
    for net in ("fetch(", "XMLHttpRequest", "WebSocket", "http://", "https://", "sendBeacon"):
        assert net not in js


def test_tile_count_up():
    import webhtml

    # plain numbers get an aria-hidden counting copy; the real value stays as text
    for value, i, f in (("12", 12, 0), ("$4.20", 4, 20), ("+3.1%", 3, 1), ("-$5.05", 5, 5)):
        cu = webhtml.count_up(value)
        assert f"--of-i: {i}; --of-f: {f}" in cu and 'aria-hidden="true"' in cu
    assert "of-cu-f2" in webhtml.count_up("$4.20") and "of-cu-f1" in webhtml.count_up("+3.1%")
    assert webhtml.count_up("-$5.05").startswith('<span class="of-cu"') and "−$" in \
        webhtml.count_up("-$5.05")
    # anything else just fades in
    for value in ("4–3", "1,204", "35 min ago", "gain $1.20", "–", "", None):
        assert webhtml.count_up(value) == ""
    html = webhtml.tiles([webhtml.Tile("ROI", "-5.0%")])
    assert '<span class="of-tv">−5.0%</span>' in html


def test_footer_keeps_required_notices():
    import webhtml

    for text in ("21+", "1-800-GAMBLER", "For information only, not betting advice",
                 "Football data provided by the", "https://www.football-data.org/"):
        assert text in webhtml.FOOTER


def test_home_status_and_next_kickoffs(tmp_path):
    eng = get_engine(f"sqlite:///{(tmp_path / 'h.db').as_posix()}")
    create_all(eng)
    build(eng, NOW)
    b = webdata.load_board(eng, NOW)
    # both upcoming matches kick off in 2 days and are priced
    assert webdata.priced_within(b, 7) == 2 and webdata.priced_within(b, 1) == 0
    nxt = webdata.next_kickoffs(b, 4)
    assert [k["home"] for k in nxt] == ["Arsenal", "Everton"]  # kickoff order, max n
    assert all(abs(sum(k["probs"].values()) - 1) < 1e-6 for k in nxt)
    assert len(webdata.next_kickoffs(b, 1)) == 1


def test_home_snippets_escape_database_text():
    import webhtml

    card = webhtml.kickoff_card(EVIL, EVIL, EVIL, EVIL, ("+120", "-150", EVIL))
    assert "<script" not in card and "<img" not in card and "&lt;script&gt;" in card
    assert 'href="matches"' in card and "−150" in card
    assert "Not priced yet" in webhtml.kickoff_card("EPL", "x", "A", "B", None)
    hero = webhtml.hero(EVIL, EVIL, EVIL)
    assert "<script" not in hero and 'class="of-pitch"' in hero
    steps = webhtml.steps([("flag", EVIL, EVIL)])
    assert "<script" not in steps and "Step 1" in steps


def test_negative_values_use_the_loss_color_only():
    import webhtml

    row = webhtml.edge_row("Edge", [("Arsenal", "-2.6%"), ("Draw", "+4.1%"), (EVIL, "0.0%")])
    assert row.count("of-neg") == 1 and "\u22122.6%" in row and "&lt;script&gt;" in row
    assert "of-neg" in webhtml.tiles([webhtml.Tile("Average CLV", "-1.2%", negative=True)])
    assert "of-neg" not in webhtml.tiles([webhtml.Tile("ROI", "-5.0%")])  # only when flagged


# --- the shared table style (webui.table) -----------------------------------------------------

def test_table_cell_formats():
    import webui

    f = webui._formatter
    assert f(webui.ODDS, "American")(130.0) == "+130"
    assert f(webui.ODDS, "American")(-109.0) == "-109"
    assert f(webui.ODDS, "Decimal")(2.3) == "2.30"
    assert f(webui.PCT, "American")(8.9) == "+8.9%"
    assert f(webui.PCT, "American")(0.04) == "0.0%"
    assert f(webui.PCT, "American")(-4.8) == "−4.8%"  # the same minus sign as money
    assert f(webui.MONEY, "American")(1250.0) == "$1,250.00"
    assert f(webui.SIGNED_MONEY, "American")(96.25) == "+$96.25"
    assert f(webui.SIGNED_MONEY, "American")(-50.0) == "−$50.00"
    assert f(webui.COUNT, "American")(7.0) == "7"
    assert f(webui.RESULT, "American") is None


def test_table_values_and_colors():
    import webui

    assert webui.odds_value(2.3, "American") == 130.0
    assert webui.odds_value(2.3, "Decimal") == 2.3
    assert webui.odds_value(None, "American") is None and webui.odds_value(1.0, "Decimal") is None
    assert webui.pct_value(0.089) == 8.9 and webui.pct_value(float("nan")) is None
    assert webui._cell_color(webui.PCT, -0.1) == f"color: {webui.LOSS}"
    assert webui._cell_color(webui.PCT, 3.0) == ""
    assert webui._cell_color(webui.PCT, float("nan")) == ""
    assert webui._cell_color(webui.RESULT, "win") == f"color: {webui.ACCENT}"
    assert webui._cell_color(webui.RESULT, "pending") == f"color: {webui.AXIS_TEXT}"


def test_match_card_probability_bar_and_chip():
    import webhtml

    bar = webhtml.prob_bar([("Arsenal", 0.43), ("Draw", 0.26), ("Man City", 0.31)])
    assert bar.count('class="of-pbar-seg') == 3
    assert "flex-grow: 0.4300" in bar and "Arsenal 43%, Draw 26%, Man City 31%" in bar
    chip = webhtml.chip(webhtml.Chip(label="Arsenal", fair="+134", best="+142",
                                     book="FanDuel", marker="edge +3.4%", prob="43%"))
    assert "43%" in chip and "edge +3.4%" in chip and "of-chip-tag" in chip
    card = webhtml.match_card("12:49 UTC", "in 20 h", "Arsenal", "Man City", [],
                              probs=[("Arsenal", 0.5), ("Draw", 0.25), ("Man City", 0.25)])
    assert "of-pbar" in card


def test_sharp_label_handles_a_missing_source():
    import webui

    assert webui.sharp_label("odds_api:pinnacle") == "Pinnacle"
    assert webui.sharp_label(None) == "sharp"
    assert webui.sharp_label(float("nan")) == "sharp"  # was "nan" on a card


def test_matches_day_picker_filters_the_cards(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    url = f"sqlite:///{(tmp_path / 'days.db').as_posix()}"
    eng = get_engine(url)
    create_all(eng)
    now = datetime.now(UTC)
    build(eng, now)
    later = now + timedelta(days=5)
    with session_scope(eng) as s:
        s.add(Match(league="EPL", season="2627", kickoff_utc=later, home_id="everton",
                    away_id="chelsea", status="scheduled"))
    for env in ("ODDSMAKER_SITE_DATABASE_URL", "ODDSMAKER_SITE_BETS_URL",
                "ODDSMAKER_SITE_BETS_PASSPHRASE"):
        monkeypatch.delenv(env, raising=False)
    at = AppTest.from_file("../app/streamlit_app.py", default_timeout=60)
    at.secrets["database"] = {"url": url}  # never the real .streamlit/secrets.toml
    at.run()
    at.switch_page("views/matches.py").run()
    assert not at.exception

    def cards() -> int:
        return " ".join(str(h.proto.body) for h in at.get("html")).count('class="of-teams"')

    picker = next(b for b in at.button_group if b.options[0].startswith("All days"))
    assert picker.options[0] == "All days (3)" and len(picker.options) >= 3
    assert cards() == 3
    picker.set_value(later.date()).run()
    assert not at.exception and cards() == 1
    page = " ".join(str(h.proto.body) for h in at.get("html"))
    assert 'class="of-day"' not in page  # one day picked: no day heading



# --- what a bet costs (pricing/cost.py, webdata.book_costs / load_book_ranking) -----------------

def test_cost_per_100_math():
    from oddsmaker.pricing import cost

    assert cost.cost_per_100(0.5, 1.9) == pytest.approx(5.0)  # -(0.95 - 1) * 100
    assert cost.cost_per_100(0.25, 3.8) == pytest.approx(5.0)
    assert cost.cost_per_100(0.5, 2.0) == pytest.approx(0.0)  # a fair price costs nothing
    # a value bet: the price beats our fair odds, so it is an expected gain (negative cost)
    assert cost.cost_per_100(0.42, 2.50) == pytest.approx(-5.0)
    for p, d in ((None, 2.0), (0.5, None), (0.0, 2.0), (1.0, 2.0), (0.5, 1.0),
                 (float("nan"), 2.0), (0.5, float("inf"))):
        assert cost.cost_per_100(p, d) is None
    assert cost.margin(2.0, 2.0, 2.0) == pytest.approx(0.5)
    assert cost.margin(1.9, 3.5, 4.2) == pytest.approx(1 / 1.9 + 1 / 3.5 + 1 / 4.2 - 1)
    assert cost.margin(1.0, 3.5, 4.2) is None and cost.margin(None, 2, 2) is None


def test_book_costs_and_cheapest_book(board):
    b, ids = board
    c = webdata.book_costs(b, ids["m1"])
    # latest pull: FanDuel 2.50/3.40/3.00 and DraftKings 2.25/3.60/3.10 (BetMGM out of
    # bounds); fair 0.42/0.28/0.30
    assert list(c.index) == ["draftkings", "fanduel"]  # config order
    assert c.loc["fanduel"].tolist() == pytest.approx([-5.0, 4.8, 10.0])  # H is a gain
    assert c.loc["draftkings"].tolist() == pytest.approx([5.5, -0.8, 7.0])
    book, avg = webdata.cheapest_book(c)
    assert book == "fanduel" and avg == pytest.approx((-5.0 + 4.8 + 10.0) / 3)
    assert webdata.cheapest_book(c.iloc[0:0]) is None


def test_board_costs_average_every_price_and_the_cheapest(board):
    b, _ = board
    avg_all, avg_best, n = webdata.board_costs(b)
    # m2 (fair 0.48/0.27/0.25, FanDuel 2.2/3.4/3.8): -5.6, 8.2, 5.0
    every = [-5.0, 5.5, 4.8, -0.8, 10.0, 7.0, -5.6, 8.2, 5.0]
    best = [-5.0, -0.8, 7.0, -5.6, 8.2, 5.0]
    assert n == 6
    assert avg_all == pytest.approx(sum(every) / len(every))
    assert avg_best == pytest.approx(sum(best) / len(best))


def test_book_ranking_uses_the_fair_price_of_each_pull(engine):
    build(engine, NOW)
    r = webdata.load_book_ranking(engine, NOW).set_index("bookmaker")
    assert list(r.index) == ["fanduel", "draftkings"]  # cheapest first; BetMGM out of bounds
    # FanDuel's older pull (2.60/3.40/3.00) is judged by the older fair price (0.40/0.29/0.31)
    older = [-4.0, 1.4, 7.0]
    assert r.loc["fanduel", "cost"] == pytest.approx(
        (sum(older) + sum([-5.0, 4.8, 10.0]) + sum([-5.6, 8.2, 5.0])) / 9)
    assert (r.loc["fanduel", "prices"], r.loc["fanduel", "matches"],
            r.loc["fanduel", "pulls"]) == (9, 2, 3)
    assert r.loc["draftkings", "cost"] == pytest.approx((5.5 - 0.8 + 7.0) / 3)
    assert r.loc["fanduel", "book"] == "FanDuel"
    assert r.loc["draftkings", "margin"] == pytest.approx(1 / 2.25 + 1 / 3.6 + 1 / 3.1 - 1)
    # nothing in the window: an empty ranking, not an error
    assert webdata.load_book_ranking(engine, NOW + timedelta(days=60)).empty


def test_cost_text():
    import webui

    assert webui.cost_text(4.8) == "$4.80"
    assert webui.cost_text(-1.2) == "gain $1.20"
    assert webui.cost_text(0.001) == "$0.00" and webui.cost_text(None) == "–"
    assert webui._formatter(webui.COST, "American")(-3.0) == "gain $3.00"
    assert webui._cell_color(webui.COST, -3.0) == f"color: {webui.ACCENT}"
    assert webui._cell_color(webui.COST, 3.0) == ""
