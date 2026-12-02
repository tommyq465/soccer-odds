"""My bets (the site's one writing page): settlement, CLV, edge, summary, and the store."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

import betstore
import webdata
from check_pages import page_problems
from oddsmaker.db.models import Match, OddsSnapshot, Prediction, Team
from oddsmaker.db.schema import create_all
from oddsmaker.db.session import get_engine, session_scope
from oddsmaker.pricing import my_bets
from oddsmaker.pricing.devig import devig

NOW = datetime(2026, 11, 30, 18, 0, tzinfo=UTC)
KICK = NOW - timedelta(days=1)  # the finished / postponed matches kicked off yesterday
BOOKS = ("draftkings", "fanduel", "betmgm")


def test_constants_match_the_pipeline():
    from oddsmaker.features.live import DECISION_MAX_SPREAD
    from oddsmaker.jobs import settle

    assert my_bets.MAX_KALSHI_SPREAD == DECISION_MAX_SPREAD
    assert my_bets.CLOSING_WINDOW == settle.CLOSING_WINDOW
    assert my_bets.VOID_STATUSES == settle.VOID_STATUSES


# --- pure rules ------------------------------------------------------------------------------

@pytest.mark.parametrize(("text", "fmt", "want"), [
    ("+150", "American", 2.5), ("150", "American", 2.5), ("-200", "American", 1.5),
    ("+100", "American", 2.0), ("2.5", "Decimal", 2.5), (" 1.91 ", "Decimal", 1.91),
])
def test_parse_odds(text, fmt, want):
    assert my_bets.parse_odds(text, fmt) == pytest.approx(want)


@pytest.mark.parametrize(("text", "fmt"), [
    ("", "American"), ("abc", "American"), ("+50", "American"), ("-99", "American"),
    ("1.0", "Decimal"), ("0.5", "Decimal"), ("nan", "Decimal"), ("5000", "Decimal"),
    ("+150", "Decimal"), ("-120", "Decimal"),  # American typed while the page shows decimal
])
def test_parse_odds_rejects(text, fmt):
    with pytest.raises(ValueError):
        my_bets.parse_odds(text, fmt)


def test_result_and_profit_rules():
    assert my_bets.result_of("H", "finished", 2, 1) == "win"
    assert my_bets.result_of("D", "finished", 1, 1) == "win"
    assert my_bets.result_of("A", "finished", 2, 1) == "loss"
    assert my_bets.result_of("H", "postponed", None, None) == "void"
    assert my_bets.result_of("H", "cancelled", None, None) == "void"
    assert my_bets.result_of("H", "scheduled", None, None) is None
    assert my_bets.result_of("H", "finished", None, None) is None  # score not in yet
    assert my_bets.profit_of("win", 20, 2.5) == 30.0
    assert my_bets.profit_of("loss", 20, 2.5) == -20.0
    assert my_bets.profit_of("void", 20, 2.5) == 0.0
    assert my_bets.profit_of(None, 20, 2.5) is None


# --- full evaluation against a database ------------------------------------------------------

PIN_CLOSE = (2.10, 3.40, 3.80)  # Pinnacle 1 h before kickoff: the closing line


def _snap(mid, book, taken, odds, source="odds_api", **kw):
    h, d, a = odds
    return OddsSnapshot(match_id=mid, source=source, bookmaker=book, kind="opening",
                        taken_at=taken, home=h, draw=d, away=a, **kw)


def _pred(mid, created, ph, pd_, pa):
    return Prediction(match_id=mid, created_at=created, model_version="t", p_model_h=ph,
                      p_model_d=pd_, p_model_a=pa, p_final_h=ph, p_final_d=pd_, p_final_a=pa)


@pytest.fixture
def engine(tmp_path):
    eng = get_engine(f"sqlite:///{(tmp_path / 'bets.db').as_posix()}")
    create_all(eng)
    with session_scope(eng) as s:
        s.add_all([Team(id=t, name=n, league=lg) for t, n, lg in (
            ("arsenal", "Arsenal", "EPL"), ("chelsea", "Chelsea", "EPL"),
            ("everton", "Everton", "EPL"), ("fulham", "Fulham", "EPL"),
            ("milan", "AC Milan", "SERIEA"), ("inter", "Inter", "SERIEA"))])
        s.flush()
        s.add_all([
            # 1: finished 2-1 home win, with Pinnacle closing and Kalshi snapshots
            Match(id=1, league="EPL", season="2627", kickoff_utc=KICK, home_id="arsenal",
                  away_id="chelsea", status="finished", home_goals=2, away_goals=1),
            # 2: postponed
            Match(id=2, league="EPL", season="2627", kickoff_utc=KICK, home_id="everton",
                  away_id="fulham", status="postponed"),
            # 3: finished 0-0, no snapshots at all (no closing price)
            Match(id=3, league="SERIEA", season="2627", kickoff_utc=KICK, home_id="milan",
                  away_id="inter", status="finished", home_goals=0, away_goals=0),
            # 4: upcoming
            Match(id=4, league="EPL", season="2627", kickoff_utc=NOW + timedelta(days=2),
                  home_id="chelsea", away_id="arsenal", status="scheduled"),
            # 5: long ago, outside the 14-day form window
            Match(id=5, league="EPL", season="2526", kickoff_utc=NOW - timedelta(days=60),
                  home_id="fulham", away_id="everton", status="finished", home_goals=1,
                  away_goals=0),
        ])
        s.flush()
        s.add_all([
            _pred(1, KICK - timedelta(hours=30), 0.44, 0.28, 0.28),
            _pred(1, KICK - timedelta(hours=5), 0.46, 0.27, 0.27),  # latest before the bet
            _pred(1, KICK - timedelta(hours=1), 0.50, 0.25, 0.25),  # after the bet
            _pred(2, KICK - timedelta(hours=5), 0.40, 0.30, 0.30),
            _pred(3, KICK - timedelta(hours=5), 0.35, 0.33, 0.32),
            _snap(1, "pinnacle", KICK - timedelta(hours=26), (2.30, 3.30, 3.40)),
            _snap(1, "pinnacle", KICK - timedelta(hours=1), PIN_CLOSE),
            _snap(1, "fanduel", KICK - timedelta(hours=1), (2.05, 3.30, 3.60)),
            # wide Kalshi spread: never a closing line; and Pinnacle wins anyway
            _snap(1, "kalshi", KICK - timedelta(minutes=30), (2.0, 3.5, 4.0), source="kalshi",
                  spread_home=0.10, spread_draw=0.01, spread_away=0.01),
            # after kickoff: never the closing line
            _snap(1, "pinnacle", KICK + timedelta(minutes=5), (1.5, 4.0, 7.0)),
        ])
    return eng


def _log(engine, **kw) -> int:
    base = {"match_id": 1, "outcome": "H", "bookmaker": "fanduel", "price": 2.40,
            "stake": 20.0, "placed_at": KICK - timedelta(hours=4)}
    return betstore.add_bet(engine, betstore.OWNER, now=NOW, books=BOOKS, **{**base, **kw})


def _evaluated(engine) -> pd.DataFrame:
    raw = betstore.list_bets(engine, betstore.OWNER)
    ctx = webdata.load_bet_context(engine, raw["match_id"].tolist())
    return webdata.evaluate_bets(raw, ctx, NOW, "shin").set_index("id")


def test_settles_a_win_with_edge_and_clv(engine):
    bid = _log(engine)
    b = _evaluated(engine).loc[bid]
    assert b["result"] == "win" and b["profit"] == pytest.approx(28.0)  # 20 * 1.40
    # fair odds from the latest prediction before the bet (0.46), not the later 0.50
    assert b["fair_p"] == pytest.approx(0.46)
    assert b["edge"] == pytest.approx(0.46 * 2.40 - 1, abs=1e-6)
    p_close = devig(np.array([PIN_CLOSE]), "shin")[0][0]
    assert b["close_p"] == pytest.approx(p_close)
    assert b["clv"] == pytest.approx(2.40 * p_close - 1, abs=1e-6)  # rounded like settle
    assert b["close_source"] == "odds_api:pinnacle"
    assert b["match"] == "Arsenal vs Chelsea" and b["pick"] == "Arsenal to win"
    assert b["league"] == "EPL"


def test_settles_a_loss(engine):
    bid = _log(engine, outcome="A", price=3.50, stake=10.0)
    b = _evaluated(engine).loc[bid]
    assert b["result"] == "loss" and b["profit"] == -10.0
    assert b["pick"] == "Chelsea to win"
    assert b["clv"] == pytest.approx(3.50 * devig(np.array([PIN_CLOSE]), "shin")[0][2] - 1,
                              abs=1e-6)


def test_postponed_match_is_void(engine):
    bid = _log(engine, match_id=2, outcome="H", price=2.5, stake=15.0)
    b = _evaluated(engine).loc[bid]
    assert b["result"] == "void" and b["profit"] == 0.0
    assert pd.isna(b["clv"])  # a voided bet has no CLV
    assert b["fair_p"] == pytest.approx(0.40)  # the fair price when placed is still shown


def test_no_closing_price(engine):
    # match 3 has no snapshots: settled from the score, CLV left empty
    no_snaps = _log(engine, match_id=3, outcome="D", price=3.2, stake=10.0)
    # match 1, but placed after the last pre-kickoff pull: no closing line *after* the bet
    late = _log(engine, placed_at=KICK - timedelta(minutes=20))
    df = _evaluated(engine)
    a, b = df.loc[no_snaps], df.loc[late]
    assert a["result"] == "win" and a["profit"] == pytest.approx(22.0)
    assert pd.isna(a["clv"]) and pd.isna(a["close_p"])
    assert b["result"] == "win" and pd.isna(b["clv"])
    assert b["fair_p"] == pytest.approx(0.50)  # the prediction 1 h before kickoff
    s = my_bets.summarize(df)
    assert s.clv_n == 0 and s.clv_mean is None


def test_bet_after_kickoff_has_no_fair_odds_and_pending_has_no_clv(engine):
    live = _log(engine, placed_at=KICK + timedelta(minutes=10))
    pending = _log(engine, match_id=4, outcome="D", price=3.4,
                   placed_at=NOW - timedelta(hours=1))
    df = _evaluated(engine)
    assert pd.isna(df.loc[live, "fair_p"]) and pd.isna(df.loc[live, "edge"])
    assert pd.isna(df.loc[live, "clv"])  # no pull after the bet and before kickoff
    assert pd.isna(df.loc[pending, "result"]) and pd.isna(df.loc[pending, "profit"])
    assert pd.isna(df.loc[pending, "clv"])  # not kicked off: no closing line yet


def test_kalshi_closing_needs_tight_spreads():
    kick = pd.Timestamp(KICK)
    snaps = pd.DataFrame([
        {"source": "kalshi", "bookmaker": "kalshi", "kind": "opening",
         "taken_at": kick - timedelta(hours=2), "home": 2.0, "draw": 3.5, "away": 4.0,
         "spread_home": 0.02, "spread_draw": 0.03, "spread_away": 0.02},
        {"source": "kalshi", "bookmaker": "kalshi", "kind": "opening",
         "taken_at": kick - timedelta(hours=1), "home": 2.1, "draw": 3.4, "away": 3.9,
         "spread_home": 0.07, "spread_draw": 0.03, "spread_away": None},
    ])
    src, p, taken = my_bets.closing_sharp(snaps, kick, kick - timedelta(hours=5), "pinnacle",
                                          "shin")
    assert src == "kalshi:kalshi" and taken == kick - timedelta(hours=2)
    assert p.sum() == pytest.approx(1.0)


def test_summary_and_breakdowns(engine):
    _log(engine)  # win +28 (EPL, FanDuel)
    _log(engine, outcome="A", price=3.50, stake=10.0, bookmaker="draftkings")  # loss -10
    _log(engine, match_id=2, price=2.5, stake=15.0)  # void (EPL, FanDuel)
    _log(engine, match_id=3, outcome="H", price=2.8, stake=5.0)  # loss -5 (Serie A)
    _log(engine, match_id=4, price=2.0, stake=7.0, placed_at=NOW)  # pending
    df = _evaluated(engine)
    s = my_bets.summarize(df)
    assert (s.bets, s.wins, s.losses, s.voids, s.pending) == (5, 1, 2, 1, 1)
    assert s.staked == 57.0 and s.settled_staked == 35.0
    assert s.profit == pytest.approx(13.0) and s.roi == pytest.approx(13.0 / 35.0)
    assert s.clv_n == 2
    by_book = my_bets.breakdown(df, "bookmaker").set_index("key")
    assert by_book.loc["fanduel", "bets"] == 4 and by_book.loc["draftkings", "bets"] == 1
    assert by_book.loc["draftkings", "roi"] == pytest.approx(-1.0)
    by_league = my_bets.breakdown(df, "league").set_index("key")
    assert by_league.loc["EPL", "bets"] == 4 and by_league.loc["SERIEA", "losses"] == 1
    assert by_league.loc["SERIEA", "clv_n"] == 0 and pd.isna(by_league.loc["SERIEA", "clv_mean"])
    assert my_bets.summarize(df.iloc[0:0]).roi is None


# --- the store -------------------------------------------------------------------------------

def test_store_edit_delete_and_viewer_separation(engine):
    bid = _log(engine)
    other = betstore.add_bet(engine, "someone-else", match_id=1, outcome="D", bookmaker="betmgm",
                             price=3.3, stake=5.0, placed_at=NOW, now=NOW, books=BOOKS)
    assert betstore.list_bets(engine, betstore.OWNER)["id"].tolist() == [bid]
    changed = {"match_id": 1, "outcome": "D", "bookmaker": "betmgm", "price": 3.3,
               "stake": 12.5, "placed_at": KICK - timedelta(hours=3)}
    assert betstore.update_bet(engine, betstore.OWNER, bid, now=NOW, books=BOOKS, **changed)
    row = betstore.list_bets(engine, betstore.OWNER).iloc[0]
    assert (row["outcome"], row["bookmaker"], row["stake"]) == ("D", "betmgm", 12.5)
    # the owner cannot change or delete someone else's bet
    assert not betstore.update_bet(engine, betstore.OWNER, other, now=NOW, books=BOOKS,
                                   **changed)
    assert not betstore.delete_bet(engine, betstore.OWNER, other)
    assert betstore.delete_bet(engine, betstore.OWNER, bid)
    assert betstore.list_bets(engine, betstore.OWNER).empty
    assert len(betstore.list_bets(engine, "someone-else")) == 1


@pytest.mark.parametrize("bad", [
    {"outcome": "X"}, {"bookmaker": "pinnacle"}, {"price": 1.0}, {"stake": 0.0},
    {"stake": -5.0}, {"placed_at": NOW + timedelta(hours=1)},
])
def test_store_rejects_bad_bets(engine, bad):
    with pytest.raises(ValueError):
        _log(engine, **bad)
    assert betstore.list_bets(engine, betstore.OWNER).empty


def test_bet_choices_window_and_included_matches(engine):
    ids = webdata.load_bet_choices(engine, NOW)["id"].tolist()
    assert sorted(ids) == [1, 2, 3, 4]  # match 5 kicked off 60 days ago
    ids = webdata.load_bet_choices(engine, NOW, include=[5])["id"].tolist()
    assert 5 in ids
    lbl = webdata.load_bet_choices(engine, NOW).set_index("id").loc[4, "label"]
    assert lbl.startswith("EPL · ") and lbl.endswith("Chelsea vs Arsenal")


# --- the page --------------------------------------------------------------------------------

def test_page_is_locked_then_logs_and_deletes_a_bet(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    url = f"sqlite:///{(tmp_path / 'app.db').as_posix()}"
    eng = get_engine(url)
    create_all(eng)
    now = datetime.now(UTC)
    with session_scope(eng) as s:
        s.add_all([Team(id="arsenal", name="Arsenal", league="EPL"),
                   Team(id="chelsea", name="Chelsea", league="EPL")])
        s.flush()
        s.add(Match(id=1, league="EPL", season="2627", kickoff_utc=now + timedelta(days=1),
                    home_id="arsenal", away_id="chelsea", status="scheduled"))
    for env in ("ODDSMAKER_SITE_DATABASE_URL", "ODDSMAKER_SITE_BETS_URL",
                "ODDSMAKER_SITE_BETS_PASSPHRASE"):
        monkeypatch.delenv(env, raising=False)
    at = AppTest.from_file("../app/streamlit_app.py", default_timeout=60)
    # explicit secrets, so the real .streamlit/secrets.toml is never read
    at.secrets["database"] = {"url": url}
    at.secrets["bets_database"] = {"url": url}
    at.secrets["bets"] = {"passphrase": "letmein-long-enough"}
    earlier = betstore.add_bet(eng, betstore.OWNER, match_id=1, outcome="A",
                               bookmaker="fanduel", price=3.0, stake=11.0, placed_at=now,
                               now=now, books=("fanduel",))
    at.run()
    at.switch_page("views/my_bets.py").run()
    assert not at.exception
    assert not page_problems(at)

    def page_text() -> str:
        return " ".join(str(h.proto.body) for h in at.get("html"))

    # locked: no summary, no log, no forms; the footer is still there
    assert len(at.dataframe) == 0 and 'class="of-tiles' not in page_text()
    assert [t.label for t in at.text_input] == ["Passphrase"]
    assert "1-800-GAMBLER" in page_text()
    at.text_input[0].input("wrong")  # the passphrase box (in a form: set, then submit)
    at.button[0].click().run()
    assert any("Wrong passphrase" in e.value for e in at.error)
    assert len(at.dataframe) == 0
    at.text_input[0].input("letmein-long-enough")
    at.button[0].click().run()
    assert not at.exception
    assert not page_problems(at)
    assert 'class="of-tiles' in page_text() and len(at.dataframe) == 3  # 2 breakdowns + the log
    assert [tab.label for tab in at.tabs] == ["Bets", "Charts", "By book & league"]
    # the rest of the form appears once a match is chosen
    assert not any(t.label.startswith("Odds (") for t in at.text_input)
    # the form sits at the top, above the summary tiles
    assert page_text().index("Log a bet") < page_text().index('class="of-tiles')
    league = next(sb for sb in at.selectbox if sb.label == "League")
    assert league.options == ["All leagues", "Premier League"]
    league.select("EPL").run()
    form_match = next(sb for sb in at.selectbox if sb.label == "Match")
    assert form_match.options[0].endswith("Arsenal vs Chelsea")
    form_match.select(1).run()
    outcome = next(r for r in at.radio if r.label == "Outcome")
    assert outcome.options == ["Arsenal win", "Draw", "Chelsea win"]  # team names, not Home
    # the form's widgets are submitted together with its button
    # the odds box follows the page's odds toggle (American by default)
    next(t for t in at.text_input if t.label == "Odds (American)").input("+150")
    next(n for n in at.number_input if n.label == "Stake ($)").set_value(25.0)
    next(b for b in at.button if b.label == "Log bet").click().run()
    assert not at.exception, at.exception
    assert not page_problems(at)
    bets = betstore.list_bets(eng, betstore.OWNER)
    bets = bets[bets["id"] != earlier]
    assert len(bets) == 1 and bets.iloc[0]["price"] == pytest.approx(2.5)
    assert bets.iloc[0]["stake"] == 25.0 and bets.iloc[0]["outcome"] == "H"
    assert any("Bet logged" in m.value for m in at.success)

    bet_box = next(sb for sb in at.selectbox if sb.label == "Edit or delete a bet")
    bet_box.select(int(bets.iloc[0]["id"])).run()
    next(b for b in at.button if b.label == "Delete bet").click().run()
    assert betstore.list_bets(eng, betstore.OWNER).shape[0] == 2  # not confirmed yet
    assert any("Yes, delete this bet" in e.value for e in at.error)
    next(c for c in at.checkbox if c.label == "Yes, delete this bet").check()
    next(b for b in at.button if b.label == "Delete bet").click().run()
    assert not at.exception
    assert not page_problems(at)
    assert betstore.list_bets(eng, betstore.OWNER)["id"].tolist() == [earlier]


# --- chart numbers ---------------------------------------------------------------------------

def _chart_bets(rows) -> pd.DataFrame:
    """rows: (id, hours after T0 placed, stake, price, edge, result, clv)."""
    t0 = datetime(2026, 11, 1, 12, tzinfo=UTC)
    df = pd.DataFrame(rows, columns=["id", "h", "stake", "price", "edge", "result", "clv"])
    df["placed_at"] = [t0 + timedelta(hours=h) for h in df["h"]]
    df["profit"] = [my_bets.profit_of(r, s, p)
                    for r, s, p in zip(df["result"], df["stake"], df["price"], strict=True)]
    return df


def test_profit_curve_expected_is_running_edge_times_stake():
    bets = _chart_bets([
        (3, 5, 10.0, 2.5, 0.05, "loss", None),  # placed second
        (1, 0, 20.0, 2.0, 0.10, "win", 0.04),  # placed first
        (2, 5, 40.0, 3.0, None, "win", None),  # same time as id 3, no fair price: 0 expected
        (4, 6, 50.0, 2.2, 0.08, "void", None),  # void: not in the curve
        (5, 7, 30.0, 2.2, 0.20, None, None),  # pending: not in the curve
    ])
    c = my_bets.profit_curve(bets)
    assert c["id"].tolist() == [1, 2, 3]  # placed_at, then id
    assert c["expected"].tolist() == pytest.approx([2.0, 0.0, 0.5])
    assert c["cum_expected"].tolist() == pytest.approx([2.0, 2.0, 2.5])
    assert c["cum_profit"].tolist() == pytest.approx([20.0, 100.0, 90.0])
    assert c["has_edge"].tolist() == [True, False, True]
    assert my_bets.profit_curve(bets[bets["result"].isna()]).empty


def test_rolling_clv_averages_the_last_window_bets():
    clvs = [0.10, -0.02, 0.04, 0.00, 0.06, -0.08, 0.03, 0.01, 0.05, -0.01, 0.07, 0.02]
    rows = [(i + 1, i, 10.0, 2.0, 0.05, "win", c) for i, c in enumerate(clvs)]
    rows.append((99, 1.5, 10.0, 2.0, 0.05, "loss", None))  # no closing line: left out
    r = my_bets.rolling_clv(_chart_bets(rows))
    assert r["n"].tolist() == list(range(1, 13))
    assert r["id"].tolist() == list(range(1, 13))
    assert r["rolling"].iloc[0] == pytest.approx(0.10)  # one bet: its own CLV
    assert r["rolling"].iloc[2] == pytest.approx((0.10 - 0.02 + 0.04) / 3)
    assert r["rolling"].iloc[9] == pytest.approx(np.mean(clvs[:10]))
    assert r["rolling"].iloc[11] == pytest.approx(np.mean(clvs[2:12]))  # the last 10 only
    assert my_bets.rolling_clv(_chart_bets([(1, 0, 10.0, 2.0, 0.1, None, None)])).empty


@pytest.mark.parametrize(("american", "band"), [
    (-120, 0), (-101, 0), (100, 1), (249, 1), (250, 2), (600, 2),
])
def test_odds_bands(american, band):
    price = my_bets.parse_odds(str(american), "American")
    assert my_bets.odds_band(price) == my_bets.ODDS_BANDS[band][0]


def test_band_breakdown_keeps_band_order():
    bets = _chart_bets([(1, 0, 10.0, 4.0, None, "loss", -0.02),
                        (2, 1, 10.0, 1.8, None, "win", 0.03),
                        (3, 2, 10.0, 1.5, None, "win", None)]).assign(book="x")
    t = my_bets.band_breakdown(bets)
    assert t["key"].tolist() == [my_bets.ODDS_BANDS[0][0], my_bets.ODDS_BANDS[2][0]]
    assert t["wins"].tolist() == [2, 0] and t["roi"].iloc[1] == pytest.approx(-1.0)


@pytest.mark.parametrize("settled", [4, 6])
def test_page_charts_need_five_settled_bets(tmp_path, monkeypatch, settled):
    """``settled`` EPL bets plus 2 Serie A ones; then the charts for Serie A alone."""
    from streamlit.testing.v1 import AppTest

    url = f"sqlite:///{(tmp_path / 'charts.db').as_posix()}"
    eng = get_engine(url)
    create_all(eng)
    now = datetime.now(UTC)
    n = settled + 2
    leagues = ["EPL"] * settled + ["SERIEA"] * 2
    teams = [(f"t{i}", f"Team {i}") for i in range(2 * n)]
    with session_scope(eng) as s:
        s.add_all([Team(id=t, name=nm, league=leagues[i // 2]) for i, (t, nm) in
                   enumerate(teams)])
        s.flush()
        for i in range(n):
            kick = now - timedelta(days=n - i)
            s.add(Match(id=i + 1, league=leagues[i], season="2627", kickoff_utc=kick,
                        home_id=teams[2 * i][0], away_id=teams[2 * i + 1][0],
                        status="finished", home_goals=i % 2, away_goals=0))
            s.flush()
            s.add_all([_pred(i + 1, kick - timedelta(hours=10), 0.45, 0.28, 0.27),
                       _snap(i + 1, "pinnacle", kick - timedelta(hours=1), PIN_CLOSE)])
    for i in range(n):
        betstore.add_bet(eng, betstore.OWNER, match_id=i + 1, outcome="H",
                         bookmaker="fanduel", price=2.3 + i / 10, stake=10.0,
                         placed_at=now - timedelta(days=n - i, hours=5), now=now,
                         books=("fanduel",))
    for env in ("ODDSMAKER_SITE_DATABASE_URL", "ODDSMAKER_SITE_BETS_URL",
                "ODDSMAKER_SITE_BETS_PASSPHRASE"):
        monkeypatch.delenv(env, raising=False)
    at = AppTest.from_file("../app/streamlit_app.py", default_timeout=60)
    at.secrets["database"] = {"url": url}  # never the real .streamlit/secrets.toml
    at.secrets["bets_database"] = {"url": url}
    at.secrets["bets"] = {"passphrase": "letmein-long-enough"}
    at.run()
    at.switch_page("views/my_bets.py").run()
    at.text_input[0].input("letmein-long-enough")
    at.button[0].click().run()
    assert not at.exception and not page_problems(at)

    def shown() -> tuple[int, int]:
        return len(at.get("vega_lite_chart")), len(at.get("progress"))

    # all leagues: 4 + 2 = 6 settled (enough), 6 + 2 = 8 (enough)
    assert shown() == (4, 0)
    assert len(at.dataframe) == 4  # odds-range table, 2 breakdowns, the log
    scope = next(b for b in at.button_group if b.label == "Show charts for")
    assert scope.options[0] == "All leagues" and len(scope.options) == 3
    scope.set_value("EPL" if settled < my_bets.MIN_CHART_BETS else "SERIEA").run()
    assert not at.exception
    # one league with 4 (or 2) settled bets: every card shows its progress instead
    assert shown() == (0, 4)
    assert len(at.dataframe) == 3  # the tables below still cover every bet
    progress = at.get("progress")[0].proto.text
    assert progress.startswith(("4 of 5", "2 of 5")) and "appears after" in progress
