"""Phase 4 live pricing: snapshot selection (no look-ahead), sharp fallback, best price, picks."""

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from oddsmaker.db.append_only import insert_odds_snapshots
from oddsmaker.db.models import Match, Team
from oddsmaker.db.schema import create_all
from oddsmaker.db.session import get_engine, session_scope
from oddsmaker.features import live
from oddsmaker.jobs import price_upcoming as pu
from oddsmaker.pricing.devig import devig
from oddsmaker.pricing.params import PricingParams

NOW = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
CUT = pd.Timestamp(NOW)
KO = NOW + timedelta(days=2)


@pytest.fixture
def engine(tmp_path):
    eng = get_engine(f"sqlite:///{(tmp_path / 't.db').as_posix()}")
    create_all(eng)
    with session_scope(eng) as s:
        s.add_all([Team(id=t, name=t, league="EPL") for t in ("a", "b", "c", "d")])
        s.flush()
        s.add_all([Match(id=1, league="EPL", season="2627", kickoff_utc=KO, home_id="a",
                         away_id="b", status="scheduled"),
                   Match(id=2, league="EPL", season="2627", kickoff_utc=KO, home_id="c",
                         away_id="d", status="scheduled")])
    return eng


def snap(mid, source, book, taken, h, d, a, kind="pre_close"):
    return dict(match_id=mid, source=source, bookmaker=book, kind=kind, taken_at=taken,
                home=h, draw=d, away=a)


def params(**kw):
    base = dict(model_version="blend-v1", p_model="elo_dc_avg", w=0.0, min_ev=0.03,
                max_gap=0.08, devig="shin", train_seasons=["2021"], price_book="market_max")
    return PricingParams(**{**base, **kw})


def test_snapshots_after_cutoff_closing_and_bad_overround_are_excluded(engine):
    with session_scope(engine) as s:
        insert_odds_snapshots(s, [
            snap(1, "odds_api", "pinnacle", NOW - timedelta(hours=1), 2.0, 3.6, 4.0),
            snap(1, "odds_api", "pinnacle", NOW + timedelta(minutes=5), 1.5, 4.0, 7.0),  # future
            snap(1, "odds_api", "pinnacle", NOW - timedelta(hours=2), 2.0, 3.6, 4.0, "closing"),
            snap(1, "odds_api", "pinnacle", NOW - timedelta(hours=3), 1.2, 3.0, 4.0),  # ovr 1.42
        ])
    df = live.load_live_snapshots(engine, [1], CUT)
    assert len(df) == 1 and df["home"].iloc[0] == 2.0


def test_sharp_prefers_pinnacle_and_falls_back_to_kalshi(engine):
    with session_scope(engine) as s:
        insert_odds_snapshots(s, [
            snap(1, "odds_api", "pinnacle", NOW - timedelta(hours=5), 2.0, 3.6, 4.0),
            snap(1, "odds_api", "pinnacle", NOW - timedelta(hours=1), 2.1, 3.5, 3.8),
            snap(1, "kalshi", "kalshi", NOW - timedelta(minutes=5), 1.9, 3.7, 4.4),
            snap(2, "kalshi", "kalshi", NOW - timedelta(minutes=5), 2.5, 3.3, 3.0),
        ])
    snaps = live.load_live_snapshots(engine, [1, 2], CUT)
    sharp = live.sharp_probabilities(snaps, "shin", pu.sharp_order("pinnacle")).set_index(
        "match_id")
    assert sharp.at[1, "sharp_source"] == "odds_api:pinnacle"
    np.testing.assert_allclose(sharp.loc[1, ["ps_h", "ps_d", "ps_a"]].to_numpy(dtype=float),
                               devig([[2.1, 3.5, 3.8]], "shin")[0])
    assert sharp.at[2, "sharp_source"] == "kalshi:kalshi"
    assert sharp.loc[2, ["ps_h", "ps_d", "ps_a"]].sum() == pytest.approx(1.0)


def test_best_price_uses_only_the_latest_pull_and_our_books(engine):
    old, new = NOW - timedelta(hours=10), NOW - timedelta(hours=1)
    with session_scope(engine) as s:
        insert_odds_snapshots(s, [
            snap(1, "odds_api", "fanduel", old, 2.5, 3.6, 3.6),  # stale, would be best home
            snap(1, "odds_api", "fanduel", new, 2.0, 3.5, 3.9),
            snap(1, "odds_api", "betmgm", new, 2.1, 3.4, 3.7),
            snap(1, "odds_api", "pinnacle", new, 2.2, 3.7, 4.0),  # sharp, never a best price
        ])
    snaps = live.load_live_snapshots(engine, [1], CUT)
    best = live.best_prices(snaps, ("fanduel", "betmgm")).iloc[0]
    assert (best["price_h"], best["book_h"]) == (2.1, "betmgm")
    assert (best["price_a"], best["book_a"]) == (3.9, "fanduel")


def _snaps(rows):
    df = pd.DataFrame(rows, columns=["match_id", "source", "bookmaker", "taken_at", "home", "draw",
                                     "away", "spread_home", "spread_draw", "spread_away"])
    df["taken_at"] = pd.to_datetime(df["taken_at"], utc=True)
    return df


# No-margin odds for 48/27/25, so the devigged sharp price is exactly that.
FAIR = (1 / 0.48, 1 / 0.27, 1 / 0.25)
T_BOOK = pd.Timestamp(NOW - timedelta(minutes=30))


def _prices(price_h=2.15, price_d=3.30, price_a=np.nan, taken=T_BOOK):
    return pd.DataFrame([{"match_id": 1, "price_h": price_h, "price_d": price_d,
                          "price_a": price_a, "book_h": "fanduel", "book_d": "betmgm",
                          "book_a": np.nan, "taken_h": taken, "taken_d": taken,
                          "taken_a": taken, "prices_taken_at": taken}])


def _display_sharp(taken=T_BOOK, source="odds_api:pinnacle"):
    return pd.DataFrame([{"match_id": 1, "sharp_source": source, "sharp_taken_at": taken,
                          "ps_h": 0.48, "ps_d": 0.27, "ps_a": 0.25}])


def test_price_matches_w0_and_value_rule():
    snaps = _snaps([(1, "odds_api", "pinnacle", T_BOOK, *FAIR, None, None, None)])
    r = pu.price_matches({1: (0.30, 0.30, 0.40)}, _display_sharp(), _prices(), params(),
                         snaps).iloc[0]
    assert (r["pf_h"], r["pf_d"], r["pf_a"]) == pytest.approx((0.48, 0.27, 0.25))  # w = 0
    assert r["ev_h"] == pytest.approx(0.48 * 2.15 - 1)  # +3.2%: a bet
    assert r["flag_h"] == "bet" and r["dsrc_h"] == "odds_api:pinnacle"
    assert r["stake_h"] == pytest.approx(0.25 * (1.15 * 0.48 - 0.52) / 1.15)
    assert r["flag_d"] == "no_bet" and r["flag_a"] == "no_price"
    # w = 1: the model alone says 0.60 at 2.15 (EV +29%), but it is 0.12 away from the sharp
    # price, so the rule flags "check news" instead of a bet.
    r = pu.price_matches({1: (0.60, 0.20, 0.20)}, _display_sharp(), _prices(), params(w=1.0),
                         snaps).iloc[0]
    assert r["ev_h"] == pytest.approx(0.60 * 2.15 - 1)
    assert r["flag_h"] == "check_news" and r["flag_d"] == "no_bet"


def test_stale_pinnacle_falls_back_to_fresh_kalshi_for_decisions_only():
    old = T_BOOK - timedelta(hours=3)
    kal = (1 / 0.50, 1 / 0.26, 1 / 0.24)
    snaps = _snaps([(1, "odds_api", "pinnacle", old, *FAIR, None, None, None),
                    (1, "kalshi", "kalshi", T_BOOK + timedelta(minutes=10), *kal,
                     0.01, 0.02, 0.01)])
    r = pu.price_matches({1: (0.3, 0.3, 0.4)}, _display_sharp(taken=old), _prices(), params(),
                         snaps).iloc[0]
    assert r["pf_h"] == pytest.approx(0.48)  # display keeps the latest (stale) Pinnacle
    assert r["dsrc_h"] == "kalshi:kalshi"
    assert r["ev_h"] == pytest.approx(0.50 * 2.15 - 1)


def test_no_fresh_sharp_means_no_pick():
    old = T_BOOK - timedelta(hours=2, minutes=1)
    snaps = _snaps([(1, "odds_api", "pinnacle", old, *FAIR, None, None, None),
                    (1, "kalshi", "kalshi", T_BOOK, *FAIR, 0.01, 0.07, 0.01)])  # spread 7c
    r = pu.price_matches({1: (0.3, 0.3, 0.4)}, _display_sharp(taken=old), _prices(), params(),
                         snaps).iloc[0]
    assert r["flag_h"] == pu.NO_FRESH_SHARP and np.isnan(r["ev_h"]) and r["stake_h"] == 0.0
    assert r["pf_h"] == pytest.approx(0.48)  # fair odds are still shown


def test_decision_sharp_takes_the_closest_snapshot_within_two_hours():
    snaps = _snaps([
        (1, "odds_api", "pinnacle", T_BOOK - timedelta(minutes=110), *FAIR, None, None, None),
        (1, "odds_api", "pinnacle", T_BOOK + timedelta(minutes=5), 2.0, 3.6, 4.0, None, None,
         None),
    ])
    ds = live.decision_sharp(snaps, 1, T_BOOK, "shin", pu.sharp_order("pinnacle"))
    assert ds.taken_at == T_BOOK + timedelta(minutes=5)
    assert live.decision_sharp(snaps, 1, T_BOOK + timedelta(hours=3), "shin",
                               pu.sharp_order("pinnacle")) is None


def test_model_probabilities_refuse_fixtures_at_or_before_cutoff():
    fx = pd.DataFrame({"match_id": [1], "home_id": ["a"], "away_id": ["b"],
                       "kickoff_utc": [CUT]})
    with pytest.raises(ValueError):
        live.model_probabilities(pd.DataFrame(), fx, CUT, "elo")


def test_run_appends_predictions_and_picks_once(engine, monkeypatch):
    with session_scope(engine) as s:
        insert_odds_snapshots(s, [
            snap(1, "odds_api", "pinnacle", NOW - timedelta(hours=1), 2.02, 3.62, 3.92),
            snap(1, "odds_api", "fanduel", NOW - timedelta(hours=1), 2.20, 3.30, 3.50),
        ])
    monkeypatch.setattr(pu, "load_pricing_params", lambda: params())
    monkeypatch.setattr(pu, "league_model_probabilities", lambda e, lg, c, h, pm: live.ModelOutput(
        {1: (0.5, 0.25, 0.25)} if lg == "EPL" else {}, {"elo": "elo-v1"}, 1000))
    out = pu.run(leagues=["EPL"], engine=engine, now=NOW)
    assert out["new_predictions"] == 1 and out["new_picks"] == 1
    again = pu.run(leagues=["EPL"], engine=engine, now=NOW + timedelta(minutes=30))
    assert again["new_predictions"] == 0 and again["unchanged"] == 1
    from sqlalchemy import select

    from oddsmaker.db.models import Pick, Prediction
    with session_scope(engine) as s:
        pred = s.scalars(select(Prediction)).one()
        pick = s.scalars(select(Pick)).one()
        assert pred.model_version == "blend-v1:elo_dc_avg(elo-v1):w=0"
        assert pred.sharp_source == "odds_api:pinnacle"
        assert pred.sharp_taken_at == NOW - timedelta(hours=1)
        assert pred.p_final_h == pytest.approx(pred.p_sharp_h)
        assert (pick.outcome, pick.bookmaker, pick.price) == ("H", "fanduel", 2.20)
        assert pick.ev == pytest.approx(pred.p_final_h * 2.20 - 1)


def test_only_scheduled_fixtures_are_priced():
    m = pd.DataFrame({"match_id": [1, 2, 3], "kickoff_utc": [CUT + pd.Timedelta(days=1)] * 3,
                      "home_goals": [None, None, None],
                      "status": ["scheduled", "postponed", "live"]})
    assert live.upcoming_fixtures(m, CUT, pd.Timedelta(days=10))["match_id"].tolist() == [1]


def test_unchanged_prediction_is_recorded_again_when_a_bet_appears():
    from oddsmaker.db.models import Prediction
    ts = NOW - timedelta(hours=1)
    prev = Prediction(model_version="v", p_model_h=0.3, p_model_d=0.3, p_model_a=0.4,
                      p_sharp_h=0.48, p_sharp_d=0.27, p_sharp_a=0.25, p_final_h=0.48,
                      p_final_d=0.27, p_final_a=0.25, sharp_taken_at=ts)
    row = {"pm_h": 0.3, "pm_d": 0.3, "pm_a": 0.4, "ps_h": 0.48, "ps_d": 0.27, "ps_a": 0.25,
           "sharp_taken_at": ts, "flag_h": "no_bet", "flag_d": "no_bet", "flag_a": "no_price"}
    assert pu.same_prediction(prev, "v", row, set())
    assert not pu.same_prediction(prev, "v", {**row, "flag_h": "bet"}, set())
    assert pu.same_prediction(prev, "v", {**row, "flag_h": "bet"}, {"H"})


def test_picks_can_be_recomputed_from_the_database_alone(engine, monkeypatch):
    """Two picks: match 1 judged by a fresh Pinnacle price; match 2 has a stale Pinnacle price
    (display) so a fresh Kalshi midpoint judges it. w = 0.5 so the blend matters."""
    from sqlalchemy import text

    from oddsmaker.pricing.value import expected_value, stake_fraction

    pull = NOW - timedelta(minutes=30)
    with session_scope(engine) as s:
        insert_odds_snapshots(s, [
            snap(1, "odds_api", "pinnacle", pull, 2.02, 3.62, 3.92),
            snap(1, "odds_api", "fanduel", pull, 2.25, 3.30, 3.50),
            snap(2, "odds_api", "pinnacle", pull - timedelta(hours=3), 2.50, 3.30, 2.95),
            snap(2, "odds_api", "betmgm", pull, 2.70, 3.20, 2.90),
        ])
        insert_odds_snapshots(s, [dict(
            match_id=2, source="kalshi", bookmaker="kalshi", kind="opening",
            taken_at=pull + timedelta(minutes=5), home=1 / 0.42, draw=1 / 0.28, away=1 / 0.30,
            spread_home=0.01, spread_draw=0.02, spread_away=0.01)])
    monkeypatch.setattr(pu, "load_pricing_params", lambda: params(w=0.5))
    model = {1: (0.50, 0.26, 0.24), 2: (0.42, 0.28, 0.30)}
    monkeypatch.setattr(pu, "league_model_probabilities", lambda e, lg, c, h, pm: live.ModelOutput(
        model if lg == "EPL" else {}, {"elo": "elo-v1"}, 1000))
    out = pu.run(leagues=["EPL"], engine=engine, now=NOW)
    assert out["new_picks"] == 2

    # Recompute using nothing but stored rows.
    sql = text("""
        SELECT k.outcome, k.price, k.ev, k.stake_frac, k.sharp_source, k.p_sharp,
               k.sharp_taken_at, p.model_version, p.p_model_h, p.p_model_d, p.p_model_a,
               p.sharp_source AS display_source
        FROM picks k JOIN predictions p ON p.id = k.prediction_id ORDER BY p.match_id""")
    with engine.connect() as conn:
        rows = conn.execute(sql).mappings().all()
    assert [(r["outcome"], r["sharp_source"], r["display_source"]) for r in rows] == [
        ("H", "odds_api:pinnacle", "odds_api:pinnacle"),
        ("H", "kalshi:kalshi", "odds_api:pinnacle")]
    for r in rows:
        w = pu.w_from_version(r["model_version"])
        p_model = {"H": r["p_model_h"], "D": r["p_model_d"], "A": r["p_model_a"]}[r["outcome"]]
        p_final = w * p_model + (1 - w) * r["p_sharp"]
        assert r["ev"] == pytest.approx(expected_value(p_final, r["price"]), abs=1e-12)
        assert r["stake_frac"] == pytest.approx(stake_fraction(p_final, r["price"]), abs=1e-12)
        assert r["sharp_taken_at"] is not None


def test_run_stores_component_models_without_changing_prices_or_picks(engine, monkeypatch):
    """p_elo_* / p_dc_* are stored for display; p_model, p_final, EV and picks are the same as
    without them (w = 0: fair odds = devigged Pinnacle)."""
    from sqlalchemy import select

    from oddsmaker.db.models import Pick, Prediction

    with session_scope(engine) as s:
        insert_odds_snapshots(s, [
            snap(1, "odds_api", "pinnacle", NOW - timedelta(hours=1), 2.02, 3.62, 3.92),
            snap(1, "odds_api", "fanduel", NOW - timedelta(hours=1), 2.20, 3.30, 3.50),
            snap(2, "odds_api", "pinnacle", NOW - timedelta(hours=1), 2.50, 3.30, 2.95),
        ])
    monkeypatch.setattr(pu, "load_pricing_params", lambda: params())
    parts = {1: {"elo": (0.54, 0.24, 0.22), "dc_goals": (0.46, 0.26, 0.28)}}  # match 2: none
    model = {1: (0.50, 0.25, 0.25), 2: (0.40, 0.30, 0.30)}
    monkeypatch.setattr(pu, "league_model_probabilities", lambda e, lg, c, h, pm: live.ModelOutput(
        model if lg == "EPL" else {}, {"elo": "elo-v1", "dc_goals": "dc-v1"}, 1000, parts))
    pu.run(leagues=["EPL"], engine=engine, now=NOW)
    with session_scope(engine) as s:
        p1, p2 = s.scalars(select(Prediction).order_by(Prediction.match_id)).all()
        pick = s.scalars(select(Pick)).one()
        assert (p1.p_elo_h, p1.p_elo_d, p1.p_elo_a) == (0.54, 0.24, 0.22)
        assert (p1.p_dc_h, p1.p_dc_d, p1.p_dc_a) == (0.46, 0.26, 0.28)
        assert (p1.p_model_h, p1.p_model_d, p1.p_model_a) == (0.50, 0.25, 0.25)
        assert p1.p_final_h == pytest.approx(p1.p_sharp_h)  # w = 0
        assert (pick.outcome, pick.price) == ("H", 2.20)
        assert pick.ev == pytest.approx(p1.p_final_h * 2.20 - 1)
        assert p2.p_elo_h is None and p2.p_dc_a is None  # no parts: NULL, not 0
