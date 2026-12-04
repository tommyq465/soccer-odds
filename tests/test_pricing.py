"""Phase 3: every pricing formula, plus the pricing backtest's no-look-ahead guarantees."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest

from oddsmaker.backtest import pricing_backtest as pb
from oddsmaker.db.models import Match, OddsSnapshot, Team
from oddsmaker.db.schema import create_all
from oddsmaker.db.session import get_engine, session_scope
from oddsmaker.pricing import devig as dv
from oddsmaker.pricing import odds as od
from oddsmaker.pricing import value as val
from oddsmaker.pricing.params import load_pricing_params

# --- odds conversions -------------------------------------------------------------------------


@pytest.mark.parametrize(("american", "decimal"), [
    (115, 2.15), (230, 3.30), (280, 3.80), (100, 2.0), (-100, 2.0), (-150, 1 + 100 / 150),
    (-200, 1.5), (1000, 11.0),
])
def test_american_to_decimal(american, decimal):
    assert od.american_to_decimal(american) == pytest.approx(decimal)


@pytest.mark.parametrize(("decimal", "american"), [
    (2.15, 115), (3.30, 230), (1.5, -200), (2.0, 100), (1.25, -400), (11.0, 1000),
])
def test_decimal_to_american(decimal, american):
    assert od.decimal_to_american(decimal) == pytest.approx(american)


def test_conversions_round_trip_and_arrays():
    dec = np.array([1.05, 1.5, 1.99, 2.0, 2.01, 3.3, 15.0])
    assert od.american_to_decimal(od.decimal_to_american(dec)) == pytest.approx(dec)


def test_conversions_reject_impossible_odds():
    for bad in (50, -99, 0):
        with pytest.raises(ValueError):
            od.american_to_decimal(bad)
    for bad in (1.0, 0.5):
        with pytest.raises(ValueError):
            od.decimal_to_american(bad)


def test_fair_odds():
    assert od.fair_decimal(0.25) == pytest.approx(4.0)
    assert od.fair_american(0.5) == pytest.approx(-100.0)
    assert od.fair_american(0.6) == pytest.approx(-150.0)  # -100 * 0.6 / 0.4
    assert od.fair_american(0.25) == pytest.approx(300.0)  # +100 * 0.75 / 0.25
    # fair American and fair decimal describe the same price
    p = np.array([0.1, 0.33, 0.5, 0.71, 0.9])
    assert od.american_to_decimal(od.fair_american(p)) == pytest.approx(od.fair_decimal(p))
    for bad in (0.0, 1.0, 1.2):
        with pytest.raises(ValueError):
            od.fair_american(bad)


def test_format_american():
    assert od.format_american(108.33) == "+108"
    assert od.format_american(-150.2) == "-150"
    assert od.format_american(-99.6) == "-100"
    assert od.format_american(99.7) == "+100"


# --- implied probability and devig ------------------------------------------------------------


def test_implied_probability_and_overround():
    assert dv.implied_probs([2.0, 4.0, 5.0]) == pytest.approx([0.5, 0.25, 0.2])
    assert dv.overround([2.0, 4.0, 5.0]) == pytest.approx(0.95)
    with pytest.raises(ValueError):
        dv.implied_probs([2.0, 1.0, 5.0])


def test_devig_multiplicative_hand_value():
    probs = dv.devig_multiplicative([[2.0, 3.0, 4.0]])  # implied 0.5, 0.3333, 0.25 -> sum 1.0833
    assert probs[0] == pytest.approx([6 / 13, 4 / 13, 3 / 13])


def test_devig_shin_reference_values():
    # Reference: penaltyblog.implied.calculate_implied(odds, method="shin")
    odds = np.array([[2.15, 3.3, 3.8], [1.2, 7.0, 15.0]])
    expected = np.array([[0.4537430836, 0.2929074161, 0.2533495002],
                         [0.8139496813, 0.1304926350, 0.0555576836]])
    assert dv.devig_shin(odds) == pytest.approx(expected, abs=1e-9)
    assert dv.shin_z(odds) == pytest.approx([0.0156690521, 0.0223959753], abs=1e-9)
    assert dv.devig_shin(odds[0]) == pytest.approx(expected[0], abs=1e-9)  # 1-D input


def test_devig_shin_properties():
    rng = np.random.default_rng(0)
    true = rng.dirichlet([4, 2.5, 2.5], size=500)
    odds = 1.0 / (true * 1.05)  # a flat 5% margin
    shin, mult = dv.devig_shin(odds), dv.devig_multiplicative(odds)
    assert shin.sum(axis=1) == pytest.approx(1.0)
    assert (shin > 0).all()
    fav, dog = odds.argmin(axis=1), odds.argmax(axis=1)
    rows = np.arange(len(odds))
    # Shin takes more margin off the longshot than multiplicative does
    assert (shin[rows, fav] >= mult[rows, fav] - 1e-12).all()
    assert (shin[rows, dog] <= mult[rows, dog] + 1e-12).all()
    assert (np.argsort(shin, axis=1) == np.argsort(mult, axis=1)).all()
    # the defining equation holds for the solved z
    z = dv.shin_z(odds)[:, None]
    pi = 1.0 / odds
    booksum = pi.sum(axis=1, keepdims=True)
    p = (np.sqrt(z**2 + 4 * (1 - z) * pi**2 / booksum) - z) / (2 * (1 - z))
    assert p.sum(axis=1) == pytest.approx(1.0, abs=1e-9)


def test_devig_shin_without_margin_falls_back_to_multiplicative():
    fair = np.array([[2.0, 3.0, 6.0]])  # sums to exactly 1
    under = np.array([[2.2, 3.4, 6.5]])  # best-price composite: below 1
    assert dv.devig_shin(fair)[0] == pytest.approx([1 / 2, 1 / 3, 1 / 6])
    assert dv.devig_shin(under) == pytest.approx(dv.devig_multiplicative(under))
    assert dv.shin_z(under) == pytest.approx([0.0])


def test_devig_dispatch():
    odds = [[2.15, 3.3, 3.8]]
    assert dv.DEFAULT_DEVIG == "shin"
    assert dv.devig(odds) == pytest.approx(dv.devig_shin(odds))
    assert dv.devig(odds, "shin") == pytest.approx(dv.devig_shin(odds))
    assert dv.devig(odds, "multiplicative") == pytest.approx(dv.devig_multiplicative(odds))
    with pytest.raises(ValueError):
        dv.devig(odds, "power")


# --- EV, Kelly, stake -------------------------------------------------------------------------


def test_worked_example():
    """Model 48/27/25 against +115/+230/+280 (CLAUDE.md conventions, PROMPTS.md Phase 3)."""
    p = np.array([0.48, 0.27, 0.25])
    book = od.american_to_decimal([115, 230, 280])
    assert book == pytest.approx([2.15, 3.30, 3.80])
    assert [od.format_american(a) for a in od.fair_american(p)] == ["+108", "+270", "+300"]
    ev = val.expected_value(p, book)
    assert ev[0] == pytest.approx(0.032)
    assert ev[1] < 0 and ev[2] < 0
    kelly = val.kelly_fraction(p[0], book[0])
    assert kelly == pytest.approx(0.032 / 1.15)
    assert round(kelly * 100, 1) == 2.8
    assert val.stake_fraction(p[0], book[0]) == pytest.approx(0.25 * 0.032 / 1.15)  # 0.70%
    assert val.classify_value(ev, p, p, min_ev=0.03).tolist() == ["bet", "no_bet", "no_bet"]


def test_expected_value():
    assert val.expected_value(0.5, 2.0) == pytest.approx(0.0)
    assert val.expected_value(0.25, 5.0) == pytest.approx(0.25)
    assert val.expected_value(0.4, 2.0) == pytest.approx(-0.2)


def test_kelly_fraction():
    assert val.kelly_fraction(0.6, 2.0) == pytest.approx(0.2)  # (1*0.6 - 0.4) / 1
    assert val.kelly_fraction(0.5, 2.0) == pytest.approx(0.0)
    assert val.kelly_fraction(0.4, 2.0) == pytest.approx(-0.2)
    # Kelly equals EV / b
    p, d = 0.3, 3.8
    assert val.kelly_fraction(p, d) == pytest.approx(val.expected_value(p, d) / (d - 1))
    with pytest.raises(ValueError):
        val.kelly_fraction(0.5, 1.0)


def test_stake_is_quarter_kelly_floored_and_capped():
    assert val.stake_fraction(0.52, 2.0) == pytest.approx(0.25 * 0.04)  # 1%
    assert val.stake_fraction(0.6, 2.0) == pytest.approx(0.02)  # quarter Kelly 5% -> 2% cap
    assert val.stake_fraction(0.58, 2.0) == pytest.approx(0.02)  # exactly at the cap
    assert val.stake_fraction(0.4, 2.0) == 0.0  # no edge, no stake
    stakes = val.stake_fraction(np.array([0.4, 0.52, 0.9]), np.array([2.0, 2.0, 2.0]))
    assert stakes == pytest.approx([0.0, 0.01, 0.02])


# --- blend and value-bet rule -----------------------------------------------------------------


def test_blend():
    pm, ps = np.array([0.5, 0.3, 0.2]), np.array([0.4, 0.3, 0.3])
    assert val.blend(pm, ps, 0.25) == pytest.approx([0.425, 0.3, 0.275])
    assert val.blend(pm, ps, 0.0) == pytest.approx(ps)
    assert val.blend(pm, ps, 1.0) == pytest.approx(pm)
    assert val.blend(pm, ps, 0.25).sum() == pytest.approx(1.0)
    with pytest.raises(ValueError):
        val.blend(pm, ps, 1.5)


def _noisy(p: np.ndarray, rng, scale: float) -> np.ndarray:
    q = np.clip(p * np.exp(rng.normal(0, scale, p.shape)), 1e-3, None)
    return q / q.sum(axis=1, keepdims=True)


def test_fit_blend_weight():
    rng = np.random.default_rng(1)
    truth = rng.dirichlet([4, 2.5, 3], size=20000)
    y = np.array([rng.choice(3, p=t) for t in truth])
    a, b = _noisy(truth, rng, 0.25), _noisy(truth, rng, 0.25)
    # two equally noisy, independent forecasts: the best mix is about half and half
    assert val.fit_blend_weight(a, b, y) == pytest.approx(0.5, abs=0.08)
    # a forecast that adds nothing to the truth gets no weight
    assert val.fit_blend_weight(_noisy(truth, rng, 0.6), truth, y) < 0.03
    # and all the weight when it is the truth itself
    assert val.fit_blend_weight(truth, _noisy(truth, rng, 0.6), y) > 0.97


def test_classify_value_rule():
    """The rule at the v1 threshold (3%); tests/test_rules_versions.py covers v2's 1%."""
    def c(ev, p_final, p_sharp, min_ev=0.03, **kw):
        return val.classify_value(ev, p_final, p_sharp, min_ev=min_ev, **kw)

    assert c(0.05, 0.50, 0.45) == "bet"
    assert c(0.03, 0.50, 0.45) == "bet"  # EV exactly at MIN_EV
    assert c(0.029, 0.50, 0.45) == "no_bet"
    assert c(0.05, 0.50, 0.42) == "bet"  # gap exactly 0.08
    assert c(0.05, 0.50, 0.41) == "check_news"  # gap 0.09
    assert c(0.05, 0.41, 0.50) == "check_news"  # the gap is absolute
    assert c(0.01, 0.50, 0.30) == "no_bet"  # no EV: nothing to check
    assert c(0.05, 0.50, np.nan) == "no_bet"  # no sharp price: never a bet
    assert c(0.02, 0.50, 0.45, min_ev=0.01) == "bet"
    assert c(0.05, 0.50, 0.45, max_gap=0.02) == "check_news"
    out = c(np.array([0.05, 0.05, 0.0]), np.array([0.5, 0.5, 0.5]), np.array([0.45, 0.3, 0.45]))
    assert out.tolist() == ["bet", "check_news", "no_bet"]


# --- pricing backtest -------------------------------------------------------------------------

SEASONS = ("2021", "2122", "2223", "2324", "2425", "2526")


def synthetic_inputs(n_per_season: int = 300, seed: int = 0):
    """Predictions, pre_close odds, results and closing odds for a made-up league."""
    rng = np.random.default_rng(seed)
    n = n_per_season * len(SEASONS)
    truth = rng.dirichlet([4.5, 2.6, 3.2], size=n)
    y = np.array([rng.choice(3, p=t) for t in truth])
    match_id = np.arange(1, n + 1)
    season = np.repeat(SEASONS, n_per_season)
    preds = pd.DataFrame({
        "match_id": match_id, "league": "EPL", "season": season,
        "kickoff_utc": pd.Timestamp("2020-08-01", tz="UTC") + pd.to_timedelta(match_id, unit="D"),
        "round_id": "r",
    })
    for model in ("elo", "dc_goals"):
        p = _noisy(truth, rng, 0.3)
        for i, o in enumerate("hda"):
            preds[f"p_{model}_{o}"] = p[:, i]

    def book(name, margin, noise):
        o = 1.0 / (_noisy(truth, rng, noise) * margin)
        return pd.DataFrame({"match_id": match_id, "bookmaker": name, "home": o[:, 0],
                             "draw": o[:, 1], "away": o[:, 2]})

    pre_close = pd.concat([book("pinnacle", 1.03, 0.03), book("market_avg", 1.05, 0.05),
                           book("bet365", 1.05, 0.08), book("market_max", 1.0, 0.08)])
    closing = pd.concat([book("pinnacle", 1.03, 0.02), book("bet365", 1.05, 0.05),
                         book("market_max", 1.0, 0.05)])
    pin = closing[closing["bookmaker"] == "pinnacle"]
    fair = dv.devig_multiplicative(pin[["home", "draw", "away"]].to_numpy())
    closing_fair = pd.DataFrame({"match_id": match_id, "bench_source": "pinnacle",
                                 "bench_h": fair[:, 0], "bench_d": fair[:, 1],
                                 "bench_a": fair[:, 2]})
    results = pd.DataFrame({"match_id": match_id, "y": y})
    return preds, pre_close, results, closing, closing_fair


@pytest.fixture(scope="module")
def inputs():
    return synthetic_inputs()


@pytest.fixture(scope="module")
def run(inputs):
    return pb.run_pipeline(*inputs, method="multiplicative")


DECISION_COLUMNS = ["match_id", "outcome", "bookmaker", "price", "p_final", "ev", "stake_frac",
                    "flag"]


def test_pipeline_splits_seasons_by_time(inputs, run):
    assert run["n_train"] == 4 * 300 and run["n_test"] == 2 * 300
    for sc in run["scenarios"].values():
        assert set(sc["flagged"]["season"]) <= {"2425", "2526"}
        assert sc["overall"]["bets"] > 0


def test_bets_are_priced_at_pre_close_never_closing(inputs, run):
    preds, pre_close, results, closing, closing_fair = inputs
    pre = pre_close.melt(id_vars=["match_id", "bookmaker"], var_name="side", value_name="pre")
    pre["outcome"] = pre["side"].map({"home": "H", "draw": "D", "away": "A"})
    for sc in run["scenarios"].values():
        bets = sc["flagged"].merge(pre, on=["match_id", "bookmaker", "outcome"])
        assert len(bets) == len(sc["flagged"])
        assert (bets["price"] == bets["pre"]).all()
        assert (bets["price"] != bets["closing_price"]).any()


def test_closing_odds_cannot_change_any_decision(inputs, run):
    preds, pre_close, results, closing, closing_fair = inputs
    junk = closing.copy()
    junk[["home", "draw", "away"]] = junk[["home", "draw", "away"]].to_numpy()[::-1] * 1.7
    junk_fair = closing_fair.copy()
    junk_fair[["bench_h", "bench_d", "bench_a"]] = 1 / 3
    other = pb.run_pipeline(preds, pre_close, results, junk, junk_fair, method="multiplicative")
    assert other["params"] == run["params"]
    for book in pb.PRICE_BOOKS:
        a, b = run["scenarios"][book], other["scenarios"][book]
        assert a["min_ev"] == b["min_ev"]
        pd.testing.assert_frame_equal(a["flagged"][DECISION_COLUMNS],
                                      b["flagged"][DECISION_COLUMNS])
        pd.testing.assert_frame_equal(a["flagged"][["won", "profit_flat", "profit_staked"]],
                                      b["flagged"][["won", "profit_flat", "profit_staked"]])
        assert not np.allclose(a["flagged"]["clv"], b["flagged"]["clv"])


def test_test_seasons_cannot_change_the_fit(inputs, run):
    """Scramble every test-season result, model probability and price: w, MIN_EV unchanged."""
    preds, pre_close, results, closing, closing_fair = inputs
    test_ids = preds.loc[preds["season"].isin(["2425", "2526"]), "match_id"]
    results2 = results.copy()
    mask = results2["match_id"].isin(test_ids)
    results2.loc[mask, "y"] = (results2.loc[mask, "y"] + 1) % 3
    preds2 = preds.copy()
    pm = preds2["match_id"].isin(test_ids)
    preds2.loc[pm, ["p_elo_h", "p_elo_a"]] = preds2.loc[pm, ["p_elo_a", "p_elo_h"]].to_numpy()
    pre2 = pre_close.copy()
    om = pre2["match_id"].isin(test_ids)
    pre2.loc[om, ["home", "away"]] = pre2.loc[om, ["away", "home"]].to_numpy()
    other = pb.run_pipeline(preds2, pre2, results2, closing, closing_fair, method="multiplicative")
    assert other["params"] == run["params"]
    assert other["model_scores"] == run["model_scores"]
    for book in pb.PRICE_BOOKS:
        assert other["scenarios"][book]["min_ev"] == run["scenarios"][book]["min_ev"]
        pd.testing.assert_frame_equal(other["scenarios"][book]["grid"],
                                      run["scenarios"][book]["grid"])


def test_select_bets_applies_the_rule(inputs):
    preds, pre_close, results, *_ = inputs
    frame = pb.build_frame(preds, pre_close, results)
    w = 0.4
    flagged = pb.select_bets(frame, "elo", w, 0.03, "bet365")
    assert set(flagged["flag"]) == {"bet", "check_news"}
    assert (flagged["ev"] >= 0.03 - 1e-9).all()
    assert flagged["p_final"].to_numpy() == pytest.approx(
        w * flagged["p_model"] + (1 - w) * flagged["p_sharp"])
    assert flagged["ev"].to_numpy() == pytest.approx(flagged["p_final"] * flagged["price"] - 1)
    gap = (flagged["p_final"] - flagged["p_sharp"]).abs()
    assert ((gap > 0.08 + 1e-9) == (flagged["flag"] == "check_news")).all()
    assert (flagged["stake_frac"] <= 0.02 + 1e-12).all() and (flagged["stake_frac"] > 0).all()
    assert flagged["stake_frac"].to_numpy() == pytest.approx(
        np.minimum(0.25 * flagged["kelly"], 0.02))
    # the average of two models is the mean of their probabilities
    avg = pb.model_probs(frame, "elo_dc_avg")
    assert avg[:, 0] == pytest.approx((frame["p_elo_h"] + frame["p_dc_goals_h"]) / 2)


def test_sharp_price_priority():
    pre = pd.DataFrame({
        "match_id": [1, 1, 1, 2, 2, 3],
        "bookmaker": ["market_avg", "pinnacle", "betfair_exchange", "market_avg",
                      "betfair_exchange", "market_avg"],
        "home": [2.0, 2.1, 2.2, 2.0, 2.2, 2.0], "draw": [3.3] * 6, "away": [3.6] * 6,
    })
    sharp = pb.sharp_probs(pre, "multiplicative").set_index("match_id")
    assert sharp["sharp_source"].to_dict() == {1: "pinnacle", 2: "betfair_exchange",
                                               3: "market_avg"}
    assert sharp.loc[1, "ps_h"] == pytest.approx(dv.devig_multiplicative([2.1, 3.3, 3.6])[0])


def test_closing_fair_probs_priority_and_method():
    closing = pd.DataFrame({
        "match_id": [1, 1, 1, 2], "bookmaker": ["market_avg", "pinnacle", "bet365", "market_avg"],
        "home": [2.0, 2.1, 1.9, 1.5], "draw": [3.3, 3.4, 3.2, 4.0], "away": [3.6, 3.7, 3.5, 6.0],
    })
    fair = pb.closing_fair_probs(closing, "shin").set_index("match_id")
    assert fair["bench_source"].to_dict() == {1: "pinnacle", 2: "market_avg"}
    assert fair.loc[1, ["bench_h", "bench_d", "bench_a"]].to_numpy(dtype=float) == pytest.approx(
        dv.devig_shin([2.1, 3.4, 3.7]))
    mult = pb.closing_fair_probs(closing, "multiplicative").set_index("match_id")
    assert mult.loc[2, "bench_a"] == pytest.approx(dv.devig_multiplicative([1.5, 4.0, 6.0])[2])
    assert fair.loc[2, "bench_a"] < mult.loc[2, "bench_a"]  # Shin shortens the longshot


def test_settle_and_clv():
    bets = pd.DataFrame({"match_id": [1, 2], "outcome": ["H", "A"], "bookmaker": "bet365",
                         "price": [2.5, 4.0], "stake_frac": [0.01, 0.02]})
    frame = pd.DataFrame({"match_id": [1, 2], "y": [0, 1]})
    settled = pb.settle(bets, frame)
    assert settled["won"].tolist() == [True, False]
    assert settled["profit_flat"].tolist() == [1.5, -1.0]
    assert settled["profit_staked"].tolist() == pytest.approx([0.015, -0.02])
    closing = pd.DataFrame({"match_id": [1, 2], "bookmaker": "bet365", "home": [2.0, 1.8],
                            "draw": [3.4, 3.6], "away": [3.9, 5.0]})
    fair = pd.DataFrame({"match_id": [1, 2], "bench_h": [0.48, 0.55], "bench_d": [0.28, 0.26],
                         "bench_a": [0.24, 0.19]})
    out = pb.add_clv(settled, closing, fair)
    assert out["clv"].tolist() == pytest.approx([2.5 * 0.48 - 1, 4.0 * 0.19 - 1])
    assert out["clv_price"].tolist() == pytest.approx([2.5 / 2.0 - 1, 4.0 / 5.0 - 1])


def test_cluster_bootstrap_ci():
    rng = np.random.default_rng(0)
    x = rng.normal(0.1, 1.0, 4000)
    lo, hi = pb.cluster_bootstrap_ci(x, np.ones_like(x), np.arange(len(x)), n_boot=1000)
    se = x.std() / np.sqrt(len(x))
    assert lo < x.mean() < hi
    assert hi - lo == pytest.approx(2 * 1.96 * se, rel=0.15)
    # perfectly correlated pairs in one cluster: the interval widens by about sqrt(2)
    lo2, hi2 = pb.cluster_bootstrap_ci(np.repeat(x, 2), np.ones(2 * len(x)),
                                       np.repeat(np.arange(len(x)), 2), n_boot=1000)
    assert hi2 - lo2 == pytest.approx(hi - lo, rel=0.15)
    assert np.isnan(pb.cluster_bootstrap_ci([1.0], [1.0], [1])[0])


def test_fit_min_ev_keeps_default_without_clear_evidence(inputs):
    preds, pre_close, results, *_ = inputs
    frame = pb.build_frame(preds, pre_close, results)
    train = frame[frame["is_train"]]
    grid, min_ev, reason = pb.fit_min_ev(train, "elo", 0.2, "bet365", default=0.03, n_boot=300)
    assert list(grid["min_ev"]) == sorted(grid["min_ev"])
    assert grid["bets"].is_monotonic_decreasing  # a higher threshold never adds bets
    assert grid["best_share"].sum() == pytest.approx(1.0)
    best = grid.loc[grid["eligible"], "profit_staked"].idxmax()
    if grid.loc[best, "vs_default_lo"] > 0:
        assert min_ev == grid.loc[best, "min_ev"]
    else:
        assert min_ev == 0.03 and reason.startswith("default kept")


def test_loaders_keep_pre_close_and_closing_apart(tmp_path):
    engine = get_engine(f"sqlite:///{(tmp_path / 'p.db').as_posix()}")
    create_all(engine)
    ko = datetime(2024, 9, 1, 14, tzinfo=UTC)
    with session_scope(engine) as s:
        s.add_all([Team(id="a", name="A", league="EPL"), Team(id="b", name="B", league="EPL")])
        s.flush()
        s.add(Match(id=1, league="EPL", season="2425", kickoff_utc=ko, home_id="a", away_id="b",
                    home_goals=2, away_goals=1, status="finished"))
        s.flush()

        def snap(book, kind, h, d, a):
            s.add(OddsSnapshot(match_id=1, source="fdcouk", bookmaker=book, kind=kind,
                               taken_at=ko if kind == "closing" else ko - timedelta(minutes=1),
                               home=h, draw=d, away=a))

        snap("pinnacle", "pre_close", 2.10, 3.40, 3.70)
        snap("pinnacle", "closing", 1.95, 3.50, 4.10)
        snap("bet365", "pre_close", 2.05, 3.30, 3.60)
        snap("bet365", "closing", 1.90, 3.40, 4.00)
        snap("market_max", "pre_close", 2.20, 3.55, 3.90)
        snap("market_avg", "pre_close", 1.50, 2.00, 2.00)  # overround 1.67: filtered out
    pre = pb.load_pre_close(engine).set_index("bookmaker")
    assert sorted(pre.index) == ["bet365", "market_max", "pinnacle"]
    assert pre.loc["pinnacle", "home"] == 2.10 and pre.loc["bet365", "away"] == 3.60
    close = pb.load_closing_for_evaluation(engine).set_index("bookmaker")
    assert sorted(close.index) == ["bet365", "pinnacle"]
    assert close.loc["pinnacle", "home"] == 1.95
    assert pb.load_results(engine).to_dict("records") == [{"match_id": 1, "y": 0}]


def test_report_and_params_round_trip(inputs, run, tmp_path):
    preds, pre_close, results, closing, _ = inputs
    alt = pb.run_pipeline(*inputs, method="shin")
    cmp = pb.devig_comparison((preds, pre_close, results), closing)
    report = pb.render_report(run, alt, cmp, notes="## Notes\n\nhand-written")
    for heading in ("## Headline", "## Flagged bets", "## MIN_EV on the training seasons",
                    "## Shin devig compared with multiplicative", "## Worked example",
                    "## Notes"):
        assert heading in report
    assert "| Fair odds | +108 | +270 | +300 |" in report
    assert "| EV | +3.2% |" in report
    path = tmp_path / "pricing.yaml"
    pb.write_params(run["params"], run["scenarios"], path, datetime(2026, 11, 16, tzinfo=UTC))
    loaded = load_pricing_params(path)
    assert loaded.w == run["params"].w and loaded.min_ev == run["params"].min_ev
    assert loaded.p_model == run["params"].p_model and loaded.model_version == pb.BLEND_VERSION
    assert loaded.train_seasons == list(pb.TRAIN_SEASONS)
