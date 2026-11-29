"""Phase 2: models, metrics, benchmark and walk-forward look-ahead guards."""

from datetime import UTC, datetime, timedelta

import numpy as np
import pandas as pd
import pytest
from penaltyblog.models import DixonColesGoalModel

from oddsmaker.backtest import metrics
from oddsmaker.backtest.benchmark import load_closing_benchmark
from oddsmaker.backtest.walk_forward import assign_rounds, predict_round
from oddsmaker.db.models import Match, OddsSnapshot, Team
from oddsmaker.db.schema import create_all
from oddsmaker.db.session import get_engine, session_scope
from oddsmaker.models import dixon_coles as dc
from oddsmaker.models import elo
from oddsmaker.pricing.devig import devig_multiplicative, overround

TEAMS = [f"t{i}" for i in range(8)]


def make_matches(n_rounds: int = 120, seed: int = 0) -> pd.DataFrame:
    """Synthetic double round-robin-ish league: one round a week, stronger teams score more."""
    rng = np.random.default_rng(seed)
    strength = np.linspace(0.5, -0.5, len(TEAMS))
    start = pd.Timestamp("2018-08-11 14:00", tz="UTC")
    rows = []
    for r in range(n_rounds):
        order = rng.permutation(len(TEAMS))
        for i in range(0, len(TEAMS), 2):
            h, a = order[i], order[i + 1]
            hg = rng.poisson(np.exp(0.25 + strength[h] - strength[a]))
            ag = rng.poisson(np.exp(strength[a] - strength[h]))
            h_sot, a_sot = hg + rng.poisson(3), ag + rng.poisson(3)
            rows.append({
                "match_id": len(rows) + 1, "league": "EPL",
                "season": ("1819", "1920", "2021")[r // 40],
                "kickoff_utc": start + pd.Timedelta(weeks=r, hours=int(i)),
                "home_id": TEAMS[h], "away_id": TEAMS[a], "home_goals": hg, "away_goals": ag,
                "home_shots": h_sot + rng.poisson(6), "away_shots": a_sot + rng.poisson(6),
                "home_sot": h_sot, "away_sot": a_sot,
            })
    return pd.DataFrame(rows)


@pytest.fixture(scope="module")
def matches() -> pd.DataFrame:
    return make_matches()


@pytest.fixture(scope="module")
def cutoff(matches) -> pd.Timestamp:
    return matches["kickoff_utc"].iloc[-40].normalize()


# --- devig and metrics -----------------------------------------------------------------------


def test_devig_multiplicative():
    odds = np.array([[2.0, 3.5, 4.0]])
    p = devig_multiplicative(odds)
    assert p.sum() == pytest.approx(1.0)
    assert overround(odds)[0] == pytest.approx(1 / 2 + 1 / 3.5 + 1 / 4)
    assert p[0, 0] == pytest.approx(0.5 / overround(odds)[0])
    with pytest.raises(ValueError):
        devig_multiplicative([[1.0, 3.0, 4.0]])


def test_scoring_rules_hand_values():
    p = np.array([[0.5, 0.3, 0.2]])
    # Home win: cumulative diffs (0.5-1, 0.8-1) -> 0.5 * (0.25 + 0.04)
    assert metrics.rps(p, [0])[0] == pytest.approx(0.145)
    # Away win: cumulative diffs (0.5, 0.8) -> 0.5 * (0.25 + 0.64)
    assert metrics.rps(p, [2])[0] == pytest.approx(0.445)
    assert metrics.log_loss(p, [1])[0] == pytest.approx(-np.log(0.3))
    assert metrics.brier(p, [0])[0] == pytest.approx(0.25 + 0.09 + 0.04)
    assert metrics.rps(np.array([[1.0, 0.0, 0.0]]), [0])[0] == 0.0
    assert list(metrics.outcome_index([2, 1, 0], [1, 1, 3])) == [0, 1, 2]


def test_calibration_table_and_bootstrap():
    p = np.tile([0.55, 0.25, 0.20], (200, 1))
    y = np.array([0] * 110 + [1] * 50 + [2] * 40)
    table = metrics.calibration_table(p, y)
    assert table["n"].sum() == 600
    assert metrics.expected_calibration_error(table) == pytest.approx(0.0, abs=1e-9)
    lo, hi = metrics.paired_bootstrap_ci(np.full(50, 0.01))
    assert lo == pytest.approx(0.01) and hi == pytest.approx(0.01)


# --- Dixon-Coles -----------------------------------------------------------------------------


def test_outcome_probs_match_penaltyblog(matches):
    model = DixonColesGoalModel(matches["home_goals"], matches["away_goals"],
                                matches["home_id"], matches["away_id"])
    model.fit()
    fit = dc.fit_goals(matches, matches["kickoff_utc"].max() + pd.Timedelta(days=1), xi=0.0)
    ours = fit.predict("t0", "t7")
    theirs = model.predict("t0", "t7").home_draw_away
    assert ours == pytest.approx(theirs, abs=1e-4)
    assert sum(ours) == pytest.approx(1.0)
    assert ours[0] > ours[2]  # t0 is the strongest team


def test_time_decay_is_measured_from_the_cutoff(matches, cutoff):
    train = dc.training_window(matches, cutoff)
    assert train["kickoff_utc"].max() < cutoff
    w = dc.time_decay_weights(train["kickoff_utc"], cutoff, xi=0.0018)
    days = (cutoff.date() - train["kickoff_utc"].iloc[-1].date()).days
    assert w[-1] == pytest.approx(np.exp(-0.0018 * days))
    assert w.max() <= 1.0
    with pytest.raises(ValueError, match="look-ahead"):
        dc.time_decay_weights(matches["kickoff_utc"], cutoff, xi=0.0018)


def _scramble_future(matches: pd.DataFrame, cutoff: pd.Timestamp) -> pd.DataFrame:
    """Same fixtures, but every result and stat at/after the cutoff is replaced by junk."""
    out = matches.copy()
    future = out["kickoff_utc"] >= cutoff
    for col in ("home_goals", "away_goals", "home_shots", "away_shots", "home_sot", "away_sot"):
        out.loc[future, col] = 9
    return out


def test_fits_ignore_everything_after_the_cutoff(matches, cutoff):
    scrambled = _scramble_future(matches, cutoff)
    for fit_fn in (dc.fit_goals, dc.fit_shots, elo.fit_elo):
        a, b = fit_fn(matches, cutoff), fit_fn(scrambled, cutoff)
        assert a.predict("t1", "t5") == pytest.approx(b.predict("t1", "t5"), abs=1e-12)


def test_shots_model(matches, cutoff):
    train = dc.training_window(matches, cutoff)
    coefs = dc.shot_proxy_coefs(train)
    assert coefs[0] > 0 and coefs[1] >= 0
    # SOT > shots (bad source rows) must not produce a negative proxy.
    assert dc.shot_proxy([5], [3], coefs)[0] == pytest.approx(5 * coefs[0])
    idx, gh, ga, prob = dc.pseudo_scorelines([1.4, 0.0], [0.9, 2.2])
    assert np.bincount(idx, weights=prob) == pytest.approx([1.0, 1.0])
    assert (gh[idx == 1] == 0).all()  # zero expected goals -> only 0 goals
    fit = dc.fit_shots(matches, cutoff, rho=-0.05)
    assert fit.rho == -0.05 and fit.model_version == "dc-shots-v1"
    p = fit.predict("t0", "t7")
    assert sum(p) == pytest.approx(1.0) and p[0] > p[2]


def test_unseen_team_gets_weak_team_prior(matches, cutoff):
    fit = dc.fit_goals(matches, cutoff)
    assert not fit.knows("promoted-fc")
    p_new = fit.predict("t0", "promoted-fc")
    assert sum(p_new) == pytest.approx(1.0)
    assert p_new[0] > fit.predict("t0", "t3")[0]  # weaker than a mid-table side
    e = elo.fit_elo(matches, cutoff)
    assert e.new_team_rating < np.mean(list(e.ratings.values()))


# --- Elo -------------------------------------------------------------------------------------


def test_elo_ratings_and_probabilities(matches, cutoff):
    fit = elo.fit_elo(matches, cutoff)
    assert fit.ratings["t0"] > fit.ratings["t7"]
    assert np.mean(list(fit.ratings.values())) == pytest.approx(1500.0)  # zero-sum updates
    p = fit.predict("t0", "t7")
    assert sum(p) == pytest.approx(1.0) and min(p) > 0 and p[0] > p[2]
    assert fit.c1 < fit.c2


def test_elo_replay_uses_pre_match_ratings(matches):
    _, _, gaps, outcomes = elo.replay(matches)
    assert (gaps[:4] == 0).all()  # first round: everyone still at 1500
    assert set(outcomes) <= {0, 1, 2}


# --- walk-forward ----------------------------------------------------------------------------


def test_assign_rounds_windows():
    kickoffs = pd.to_datetime([
        "2024-03-01 20:00", "2024-03-02 15:00", "2024-03-04 20:00",  # Fri, Sat, Mon -> one round
        "2024-03-05 19:45", "2024-03-07 20:00",  # Tue, Thu -> midweek round
        "2024-03-08 20:00",  # next Friday
    ], utc=True)
    df = pd.DataFrame({"kickoff_utc": kickoffs, "league": "EPL"})
    assert list(assign_rounds(df)) == [
        "EPL:2024-03-01", "EPL:2024-03-01", "EPL:2024-03-01",
        "EPL:2024-03-05", "EPL:2024-03-05", "EPL:2024-03-08",
    ]


def test_predict_round_is_blind_to_the_round_and_later(matches):
    rounds = assign_rounds(matches)
    fixtures = matches[rounds == rounds.iloc[-41]]
    cutoff = fixtures["kickoff_utc"].min().normalize()
    base = predict_round(matches, fixtures, cutoff, xi=dc.DEFAULT_XI)
    scrambled = _scramble_future(matches, cutoff)
    again = predict_round(scrambled, scrambled[rounds == rounds.iloc[-41]], cutoff,
                          xi=dc.DEFAULT_XI)
    assert len(base) == len(fixtures) * 3
    for a, b in zip(base, again, strict=True):
        assert (a["match_id"], a["model"]) == (b["match_id"], b["model"])
        assert (a["p_home"], a["p_draw"], a["p_away"]) == pytest.approx(
            (b["p_home"], b["p_draw"], b["p_away"]), abs=1e-12)
        assert a["p_home"] + a["p_draw"] + a["p_away"] == pytest.approx(1.0)
    with pytest.raises(ValueError, match="before the training cutoff"):
        predict_round(matches, fixtures, cutoff + pd.Timedelta(days=3), xi=dc.DEFAULT_XI)


# --- benchmark -------------------------------------------------------------------------------


def test_closing_benchmark_priority_and_filters(tmp_path):
    engine = get_engine(f"sqlite:///{(tmp_path / 'b.db').as_posix()}")
    create_all(engine)
    ko = datetime(2025, 3, 1, 15, 0, tzinfo=UTC)

    def snap(match_id, book, kind, h, d, a):
        taken = ko if kind == "closing" else ko - timedelta(minutes=1)
        return OddsSnapshot(match_id=match_id, source="fdcouk", bookmaker=book, kind=kind,
                            taken_at=taken, home=h, draw=d, away=a)

    with session_scope(engine) as s:
        s.add_all([Team(id="a", name="A", league="EPL"), Team(id="b", name="B", league="EPL"),
                   Team(id="c", name="C", league="EPL")])
        s.flush()
        s.add_all([
            Match(id=1, league="EPL", season="2425", kickoff_utc=ko, home_id="a", away_id="b"),
            Match(id=2, league="EPL", season="2425", kickoff_utc=ko, home_id="b", away_id="c"),
            Match(id=3, league="EPL", season="2425", kickoff_utc=ko, home_id="c", away_id="a"),
            Match(id=4, league="EPL", season="2425", kickoff_utc=ko, home_id="a", away_id="c"),
        ])
        s.flush()
        s.add_all([
            snap(1, "pinnacle", "closing", 2.05, 3.60, 3.90),   # preferred
            snap(1, "market_avg", "closing", 2.00, 3.50, 3.80),
            snap(2, "market_avg", "closing", 1.50, 4.20, 6.50),  # fallback
            snap(3, "pinnacle", "closing", 2.50, 3.60, 3.90),   # overround < 1.01 -> dropped
            snap(3, "market_avg", "closing", 2.30, 3.40, 3.10),  # ...so fallback is used
            snap(4, "pinnacle", "pre_close", 2.05, 3.60, 3.90),  # not a closing line
            snap(4, "bet365", "closing", 2.00, 3.50, 3.75),     # not a benchmark book
        ])
    bench = load_closing_benchmark(engine).set_index("match_id")
    assert dict(bench["bench_source"]) == {1: "pinnacle", 2: "market_avg", 3: "market_avg"}
    assert bench[["bench_h", "bench_d", "bench_a"]].sum(axis=1).to_numpy() == pytest.approx(1.0)
    assert bench.loc[1, "bench_h"] == pytest.approx((1 / 2.05) / (1 / 2.05 + 1 / 3.6 + 1 / 3.9))


def test_live_component_probabilities_are_the_parts_of_the_average(matches, cutoff):
    """features.live keeps Elo's and Dixon-Coles' own 1X2 (stored for display only); their
    mean is exactly p_model, and both are fit only on matches before the cutoff."""
    from oddsmaker.features import live

    fx = pd.DataFrame({"match_id": [99], "home_id": [TEAMS[0]], "away_id": [TEAMS[3]],
                       "kickoff_utc": [cutoff + pd.Timedelta(days=1)]})
    out = live.model_probabilities(matches, fx, cutoff, "elo_dc_avg")
    parts = out.parts[99]
    assert set(parts) == {"elo", "dc_goals"}
    assert np.mean([parts["elo"], parts["dc_goals"]], axis=0) == pytest.approx(out.probs[99])
    assert parts["elo"] != pytest.approx(parts["dc_goals"])
    later = live.model_probabilities(_scramble_future(matches, cutoff), fx, cutoff, "elo_dc_avg")
    assert later.parts[99] == out.parts[99]  # results after the cutoff change nothing
    assert set(live.model_probabilities(matches, fx, cutoff, "elo").parts[99]) == {"elo"}
