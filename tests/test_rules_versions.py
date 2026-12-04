"""Pricing rules versions (user decision 2026-12-04): v1 = MIN_EV 3% frozen 2026-11-16, v2 = MIN_EV
1% frozen 2026-12-04, nothing else different; picks store their rules version; the Track record
keeps each version's picks apart and never re-scores old ones."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import pytest
import yaml
from sqlalchemy import select, text

import webdata
from oddsmaker.backtest import pricing_backtest as pb
from oddsmaker.db.models import Match, Pick, Prediction, Team
from oddsmaker.db.schema import add_missing_columns, create_all
from oddsmaker.db.session import get_engine, session_scope
from oddsmaker.jobs import price_upcoming as pu
from oddsmaker.pricing import value as val
from oddsmaker.pricing.params import PARAMS_YAML, load_pricing_params

V2_START = datetime(2026, 12, 4, tzinfo=UTC)


def test_config_is_rules_v2_at_one_percent_and_keeps_v1_history():
    p = load_pricing_params()
    assert p.rules_version == "v2" and p.min_ev == 0.01
    assert p.min_ev_by_price_book == {"market_max": 0.01, "bet365": 0.01}
    assert p.current_rules.frozen_at == date(2026, 12, 4) and p.current_rules.ended_at is None
    v1 = p.rules("v1")
    assert (v1.min_ev, v1.frozen_at, v1.ended_at) == (0.03, date(2026, 11, 16), date(2026, 12, 4))
    assert p.current_rules.start == V2_START
    # everything except MIN_EV is unchanged from v1
    assert (p.p_model, p.w, p.max_gap, p.devig, p.price_book) == (
        "elo_dc_avg", 0.0, 0.08, "shin", "market_max")
    assert val.DEFAULT_MIN_EV == 0.01


def test_min_ev_that_disagrees_with_its_rules_version_is_refused(tmp_path):
    doc = yaml.safe_load(PARAMS_YAML.read_text(encoding="utf-8"))
    doc["min_ev"] = 0.03  # v2 says 1%
    bad = tmp_path / "pricing.yaml"
    bad.write_text(yaml.safe_dump(doc), encoding="utf-8")
    with pytest.raises(ValueError, match="does not match rules v2"):
        load_pricing_params(bad)


def test_one_percent_threshold():
    c = val.classify_value
    assert c(0.012, 0.5, 0.5, min_ev=0.01) == "bet"
    assert c(0.010, 0.5, 0.5, min_ev=0.01) == "bet"  # exactly at MIN_EV
    assert c(0.009, 0.5, 0.5, min_ev=0.01) == "no_bet"
    assert c(0.012, 0.5, 0.5, min_ev=0.03) == "no_bet"  # the same edge was not a v1 bet
    assert c(0.02, 0.60, 0.50, min_ev=0.01) == "check_news"  # the 0.08 gap is unchanged


def test_model_version_carries_the_rules_version_and_w_still_parses():
    p = load_pricing_params()
    v = pu.model_version(p, {"elo": "elo-v1", "dc_goals": "dc-goals-v1"})
    assert v == "blend-v1:elo_dc_avg(dc-goals-v1+elo-v1):rules=v2:w=0"
    assert len(v) <= 64 and pu.w_from_version(v) == 0.0  # predictions.model_version is 64 chars
    v1 = pu.model_version(p.model_copy(update={"rules_version": "v1"}), {"elo": "elo-v1"})
    assert v1 == "blend-v1:elo_dc_avg(elo-v1):w=0"  # v1 strings stay as they were


def test_old_database_gets_the_rules_version_column(tmp_path):
    eng = get_engine(f"sqlite:///{(tmp_path / 'old.db').as_posix()}")
    create_all(eng)
    with eng.begin() as conn:
        conn.execute(text("ALTER TABLE picks DROP COLUMN rules_version"))
    eng.dispose()  # SQLite: the connection that dropped the column keeps a stale schema
    assert add_missing_columns(eng) == ["picks.rules_version"]
    assert add_missing_columns(eng) == []  # idempotent


# --- Track record -----------------------------------------------------------------------------

@pytest.fixture
def engine(tmp_path):
    eng = get_engine(f"sqlite:///{(tmp_path / 'r.db').as_posix()}")
    create_all(eng)
    return eng


def _pick_on(s, mid, created, outcome, price, rules, result=None):
    pred = Prediction(match_id=mid, created_at=created, model_version="blend-v1:x:w=0",
                      p_model_h=0.4, p_model_d=0.3, p_model_a=0.3, p_sharp_h=0.4,
                      p_sharp_d=0.3, p_sharp_a=0.3, p_final_h=0.4, p_final_d=0.3, p_final_a=0.3)
    s.add(pred)
    s.flush()
    s.add(Pick(prediction_id=pred.id, outcome=outcome, bookmaker="fanduel", price=price,
               ev=0.02, stake_frac=0.005, result=result, rules_version=rules))


def build(engine):
    """v1 picks (3%) on 20 Nov and on the morning of 4 Dec before the merge (rules_version NULL,
    as written by the old code), and v2 picks (1%) after it; plus a v1 match bet again under v2."""
    with session_scope(engine) as s:
        s.add_all([Team(id=t, name=t.title(), league="EPL") for t in ("a", "b", "c", "d")])
        s.flush()
        s.add_all([
            Match(id=1, league="EPL", season="2627", kickoff_utc=datetime(2026, 11, 22, 15,
                  tzinfo=UTC), home_id="a", away_id="b", status="finished", home_goals=2,
                  away_goals=0),
            Match(id=2, league="EPL", season="2627", kickoff_utc=datetime(2026, 12, 6, 15,
                  tzinfo=UTC), home_id="c", away_id="d", status="scheduled"),
        ])
        s.flush()
        _pick_on(s, 1, datetime(2026, 11, 20, 9, tzinfo=UTC), "H", 2.5, None, "win")
        _pick_on(s, 2, datetime(2026, 12, 4, 6, tzinfo=UTC), "A", 3.4, None)  # v1, before merge
        _pick_on(s, 2, datetime(2026, 12, 4, 20, tzinfo=UTC), "A", 3.3, "v2")  # same bet, v2
        _pick_on(s, 2, datetime(2026, 12, 4, 20, tzinfo=UTC), "D", 3.6, "v2")


def test_track_record_counts_each_rules_version_separately(engine):
    build(engine)
    v2 = webdata.load_track_record(engine, V2_START, "v2")
    v1 = webdata.load_track_record(engine, webdata.FREEZE, "v1")
    assert (v2.made, v2.settled, v2.rules) == (2, 0, "v2")
    assert (v1.made, v1.settled, v1.wins) == (2, 1, 1)  # NULL rules_version = v1, kept as made
    assert v1.flat_roi == pytest.approx(1.5)  # scored at its own price, never re-scored at 1%
    assert sorted(v1.picks["price"]) == [2.5, 3.4] and sorted(v2.picks["price"]) == [3.3, 3.6]
    # fair odds calibration does not depend on the threshold: every finished match since 16 Nov
    assert v2.fair_matches == v1.fair_matches == 1


def test_pick_history_lists_both_versions_with_their_rules(engine):
    build(engine)
    h = webdata.load_pick_history(engine)
    assert len(h) == 4  # the v1 and v2 bets on the same outcome are deduplicated separately
    assert sorted(h["rules_version"]) == ["v1", "v1", "v2", "v2"]


def test_site_reads_a_database_without_the_column_yet(engine):
    """The site deploys on merge; Supabase gets the column only when a job runs create_all."""
    build(engine)
    with engine.begin() as conn:
        conn.execute(text("ALTER TABLE picks DROP COLUMN rules_version"))
    engine.dispose()  # SQLite: the connection that dropped the column keeps a stale schema
    assert webdata.load_track_record(engine, webdata.FREEZE, "v1").made == 3  # all count as v1
    assert webdata.load_track_record(engine, V2_START, "v2").made == 0
    assert set(webdata.load_pick_history(engine)["rules_version"]) == {"v1"}
    webdata.load_board(engine, datetime(2026, 12, 5, tzinfo=UTC))  # no crash on the board


def test_rules_periods_and_change_note():
    import webui

    periods = webdata.rules_periods()
    assert [(r.version, r.min_ev) for r in periods] == [("v1", 0.03), ("v2", 0.01)]
    note = webui.rules_change_note()
    assert "changed from 3% to 1% on 4 Dec 2026" in note and "less certain" in note


# --- pricing job and backtest ------------------------------------------------------------------

def test_new_picks_store_rules_v2_and_a_two_percent_edge_now_qualifies(tmp_path, monkeypatch):
    from oddsmaker.db.append_only import insert_odds_snapshots
    from oddsmaker.features import live
    from oddsmaker.pricing.devig import devig

    now = datetime(2026, 12, 5, 12, tzinfo=UTC)
    p_h = devig([[2.02, 3.62, 3.92]], "shin")[0][0]
    price = round(1.02 / p_h, 2)  # about a 2% edge: a bet at 1%, not at 3%
    stats = {}
    for rules, min_ev in (("v1", 0.03), ("v2", 0.01)):
        eng = get_engine(f"sqlite:///{(tmp_path / f'{rules}.db').as_posix()}")
        create_all(eng)
        with session_scope(eng) as s:
            s.add_all([Team(id=t, name=t, league="EPL") for t in ("a", "b")])
            s.flush()
            s.add(Match(id=1, league="EPL", season="2627", kickoff_utc=now + timedelta(days=1),
                        home_id="a", away_id="b", status="scheduled"))
            s.flush()
            insert_odds_snapshots(s, [dict(
                match_id=1, source="odds_api", bookmaker=b, kind="pre_close",
                taken_at=now - timedelta(hours=1), home=h, draw=d, away=a)
                for b, h, d, a in (("pinnacle", 2.02, 3.62, 3.92), ("fanduel", price, 3.3, 3.5))])
        params = load_pricing_params().model_copy(update={"rules_version": rules,
                                                          "min_ev": min_ev})
        monkeypatch.setattr(pu, "load_pricing_params", lambda p=params: p)
        monkeypatch.setattr(pu, "league_model_probabilities",
                            lambda e, lg, c, h, pm: live.ModelOutput(
                                {1: (0.5, 0.25, 0.25)} if lg == "EPL" else {},
                                {"elo": "elo-v1"}, 1000))
        stats[rules] = pu.run(leagues=["EPL"], engine=eng, now=now)
        with session_scope(eng) as s:
            picks = list(s.scalars(select(Pick)))
            assert [pk.rules_version for pk in picks] == ([rules] if picks else [])
    assert stats["v1"].get("new_picks", 0) == 0 and stats["v2"]["new_picks"] == 1


def test_refit_keeps_the_user_set_rules(tmp_path):
    path = tmp_path / "pricing.yaml"
    path.write_text(PARAMS_YAML.read_text(encoding="utf-8"), encoding="utf-8")
    fitted = pb.FittedParams(p_model="elo_dc_avg", w=0.0, min_ev=0.03, max_gap=0.08,
                             devig="shin", train_seasons=("2021",), price_book="market_max")
    pb.write_params(fitted, {"market_max": {"min_ev": 0.03}, "bet365": {"min_ev": 0.03}}, path,
                    datetime(2026, 12, 5, tzinfo=UTC))
    p = load_pricing_params(path)
    assert (p.min_ev, p.rules_version) == (0.01, "v2")
    assert p.min_ev_by_price_book == {"market_max": 0.01, "bet365": 0.01}
    assert [r.version for r in p.rules_history] == ["v1", "v2"]
    assert p.train_seasons == ["2021"]  # the fitted parts are still written


def test_fixed_min_ev_backtest_never_overwrites_the_v1_report():
    with pytest.raises(SystemExit):
        pb.main(["--min-ev", "0.01", "--report", str(pb.REPORT_MD)])
    assert pb.V2_REPORT_MD.name == "pricing_v2_1pct.md" and pb.V2_REPORT_MD != pb.REPORT_MD
    assert "chosen on 2026-12-04, after" in pb.v2_preface(0.01)


def test_pages_show_the_change_note_and_a_separate_v1_section(tmp_path, monkeypatch):
    from streamlit.testing.v1 import AppTest

    url = f"sqlite:///{(tmp_path / 'pages.db').as_posix()}"
    eng = get_engine(url)
    create_all(eng)
    build(eng)
    for env in ("ODDSMAKER_SITE_DATABASE_URL", "ODDSMAKER_SITE_BETS_URL",
                "ODDSMAKER_SITE_BETS_PASSPHRASE"):
        monkeypatch.delenv(env, raising=False)
    at = AppTest.from_file("../app/streamlit_app.py", default_timeout=60)
    at.secrets["database"] = {"url": url}  # never the real .streamlit/secrets.toml
    at.run()
    note = "changed from 3% to 1% on 4 Dec 2026"
    at.switch_page("views/track_record.py").run()
    assert not at.exception
    html = " ".join(h.proto.body for h in at.get("html"))
    assert note in html
    assert "Rules v2 · 1% edge · since 4 Dec 2026" in html
    assert "Rules v1 · 3% edge · 16 Nov 2026 – 4 Dec 2026" in html
    at.switch_page("views/value_bets.py").run()
    assert not at.exception
    assert note in " ".join(h.proto.body for h in at.get("html"))
    assert "at least 1% more than our fair odds" in " ".join(h.proto.body for h in at.get("html"))


def test_refit_that_changes_w_under_a_rules_version_warns(tmp_path, caplog):
    path = tmp_path / "pricing.yaml"
    path.write_text(PARAMS_YAML.read_text(encoding="utf-8"), encoding="utf-8")
    fitted = pb.FittedParams(p_model="elo_dc_avg", w=0.25, min_ev=0.03, max_gap=0.08,
                             devig="shin", train_seasons=("2021",), price_book="market_max")
    with caplog.at_level("WARNING"):
        pb.write_params(fitted, {"market_max": {"min_ev": 0.03}}, path,
                        datetime(2026, 12, 5, tzinfo=UTC))
    assert "refit changes w from 0.0 to 0.25 under rules v2" in caplog.text
    assert load_pricing_params(path).min_ev == 0.01  # MIN_EV still the user-set v2 value
