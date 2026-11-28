"""Phase 6: run state in the database, workflow gates, settle/CLV, the pipeline runner."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pytest

from oddsmaker.config import normalize_database_url
from oddsmaker.db.append_only import insert_odds_snapshots
from oddsmaker.db.models import JobState, Match, OddsApiUsage, Pick, Prediction, Team
from oddsmaker.db.schema import create_all
from oddsmaker.db.session import get_engine, session_scope
from oddsmaker.db.state import DbState, import_usage_logs, llm_tokens_since
from oddsmaker.jobs import gate, settle

NOW = datetime(2026, 11, 28, 13, 7, tzinfo=UTC)


@pytest.fixture
def engine(tmp_path):
    eng = get_engine(f"sqlite:///{(tmp_path / 'a.db').as_posix()}")
    create_all(eng)
    with session_scope(eng) as s:
        s.add_all([Team(id=t, name=t.title(), league="EPL") for t in ("ars", "che", "liv", "eve")])
    return eng


def _match(s, mid, ko, home="ars", away="che", status="scheduled", hg=None, ag=None):
    s.add(Match(id=mid, league="EPL", season="2627", kickoff_utc=ko, home_id=home, away_id=away,
                status=status, home_goals=hg, away_goals=ag))
    s.flush()


def _snap(s, mid, taken, book="pinnacle", source="odds_api", odds=(2.0, 3.5, 4.0), **kw):
    insert_odds_snapshots(s, [dict(match_id=mid, source=source, bookmaker=book, kind="pre_close",
                                   taken_at=taken, home=odds[0], draw=odds[1], away=odds[2],
                                   **kw)])


# --- config ------------------------------------------------------------------------------------

@pytest.mark.parametrize("url,want", [
    ("postgresql://u:p@db.x.supabase.co:5432/postgres",
     "postgresql+psycopg://u:p@db.x.supabase.co:5432/postgres"),
    ("postgres://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
    ("postgresql+psycopg://u:p@h/db", "postgresql+psycopg://u:p@h/db"),
    ("sqlite:///:memory:", "sqlite:///:memory:"),
])
def test_database_url_normalised(url, want):
    assert normalize_database_url(url) == want


def test_keys_are_secret_in_settings():
    from oddsmaker.config import Settings

    s = Settings(odds_api_key="abc123", football_data_org_key="xyz789")
    assert "abc123" not in repr(s) and "xyz789" not in repr(s)
    assert s.odds_api_key.get_secret_value() == "abc123"


def test_runner_refuses_sqlite_on_github_actions(monkeypatch):
    from oddsmaker.config import require_production_db

    monkeypatch.setenv("GITHUB_ACTIONS", "true")
    with pytest.raises(SystemExit, match="DATABASE_URL"):
        require_production_db()


# --- run state ---------------------------------------------------------------------------------

def test_db_state_roundtrip_and_overwrite(engine):
    st = DbState(engine)
    assert st.get("k", "dflt") == "dflt"
    st.set("k", {"a": 1})
    st.set("k", {"a": 2})
    assert DbState(engine).get("k") == {"a": 2}  # a new process / runner sees it
    with session_scope(engine) as s:
        assert s.query(JobState).count() == 1


def test_usage_logs_imported_once(engine, tmp_path):
    llm_log, odds_log = tmp_path / "l.jsonl", tmp_path / "o.jsonl"
    at = datetime.now(UTC).isoformat()
    llm_log.write_text(json.dumps({"at": at, "agent": "team_news", "provider": "groq",
                                   "model": "m", "attempt": 1, "input_tokens": 100,
                                   "output_tokens": 50, "ok": True}) + "\n")
    odds_log.write_text(json.dumps({"ts": at, "endpoint": "odds", "sport": "soccer_epl",
                                    "status": 200, "remaining": 400, "used": 100,
                                    "last": 1}) + "\nnot json\n")
    # the table already has a newer row: the older file rows are still merged in
    from oddsmaker.db.state import record_llm_usage

    record_llm_usage(engine, {"at": datetime.now(UTC).isoformat(), "agent": "review",
                              "provider": "groq", "model": "m", "attempt": 1,
                              "input_tokens": 7, "output_tokens": 3, "ok": True})
    assert import_usage_logs(engine, llm_log, odds_log) == {
        "llm_usage": 1, "odds_api_usage": 1, "skipped_lines": 1}
    assert import_usage_logs(engine, llm_log, odds_log) == {
        "llm_usage": 0, "odds_api_usage": 0, "skipped_lines": 1}
    since = datetime.now(UTC) - timedelta(hours=1)
    assert llm_tokens_since(engine, "groq", "m", since) == 160
    assert llm_tokens_since(engine, "groq", "other-model", since) == 0


# --- gates -------------------------------------------------------------------------------------

def test_tick_slot_is_the_scheduled_minute():
    assert gate.tick_slot(datetime(2026, 11, 28, 13, 7, tzinfo=UTC)).minute == 7
    late = gate.tick_slot(datetime(2026, 11, 28, 13, 21, 40, tzinfo=UTC))  # started 14 min late
    assert (late.hour, late.minute) == (13, 7)
    assert gate.tick_slot(datetime(2026, 11, 28, 13, 3, tzinfo=UTC)).minute == 37


def test_tick_gate_band_dedupe_and_catch_up(engine):
    with session_scope(engine) as s:
        _match(s, 1, NOW + timedelta(minutes=53))  # in the 45-75 band
        _match(s, 2, NOW + timedelta(hours=3), "liv", "eve")
    leagues, why = gate.tick(engine, NOW)
    assert leagues == ["EPL"] and "band" in why
    # a run GitHub started 14 minutes late makes the same decision
    assert gate.tick(engine, NOW + timedelta(minutes=14))[0] == ["EPL"]
    # nothing in the band an hour earlier
    assert gate.tick(engine, NOW - timedelta(hours=1))[0] == []
    # once the window was pulled, a re-run does not go again
    with session_scope(engine) as s:
        s.add(OddsApiUsage(ts=NOW + timedelta(minutes=1), endpoint="odds", sport="soccer_epl",
                           status=200, last=1))
    assert gate.tick(engine, NOW + timedelta(minutes=2))[0] == []


def test_tick_gate_catches_up_a_dropped_run(engine):
    with session_scope(engine) as s:
        _match(s, 1, NOW + timedelta(minutes=53))
    # the 13:07 run never happened; at 13:37 the kickoff is 23 min away and was never pulled
    leagues, why = gate.tick(engine, NOW + timedelta(minutes=30))
    assert leagues == ["EPL"] and "catch-up" in why
    # too close to kickoff: no pull
    assert gate.tick(engine, NOW + timedelta(minutes=40))[0] == []


def test_early_gate(engine):
    with session_scope(engine) as s:
        _match(s, 1, NOW + timedelta(hours=60))
    assert gate.early(engine, NOW)[0] == ["EPL"]
    with session_scope(engine) as s:
        s.add(OddsApiUsage(ts=NOW - timedelta(hours=3), endpoint="odds", sport="soccer_epl",
                           status=200, last=1))
    assert gate.early(engine, NOW)[0] == []  # pulled under 24 h ago
    assert gate.early(engine, NOW + timedelta(hours=22))[0] == ["EPL"]


def test_settle_gate_waits_for_the_round_to_end(engine):
    with session_scope(engine) as s:
        _match(s, 1, NOW - timedelta(hours=10), status="finished", hg=1, ag=0)
        _match(s, 2, NOW + timedelta(hours=6), "liv", "eve")
    assert gate.settle(engine, NOW)[0] == []  # more matches today
    assert gate.settle(engine, NOW + timedelta(hours=9))[0] == ["ALL"]  # round over
    with session_scope(engine) as s:  # kicked off 1 h before the next run: not settleable yet
        _match(s, 3, NOW + timedelta(hours=8), "eve", "ars")
    DbState(engine).set("last_run:settle", (NOW + timedelta(hours=9)).isoformat())
    assert gate.settle(engine, NOW + timedelta(hours=20))[0] == ["ALL"]  # so it counts now
    DbState(engine).set("last_run:settle", (NOW + timedelta(hours=20)).isoformat())
    assert gate.settle(engine, NOW + timedelta(hours=30))[0] == []


# --- settle / CLV --------------------------------------------------------------------------------

def _pick(s, mid, created, outcome="H", price=2.2, book="fanduel"):
    pred = Prediction(match_id=mid, created_at=created, model_version="v:w=0", p_model_h=0.4,
                      p_model_d=0.3, p_model_a=0.3, p_final_h=0.45, p_final_d=0.28,
                      p_final_a=0.27)
    s.add(pred)
    s.flush()
    pick = Pick(prediction_id=pred.id, outcome=outcome, bookmaker=book, price=price, ev=0.05,
                stake_frac=0.01)
    s.add(pick)
    s.flush()
    return pick.id


def test_settle_result_and_clv_from_the_closing_line_after_the_pick(engine):
    ko = NOW - timedelta(hours=5)
    with session_scope(engine) as s:
        _match(s, 1, ko, status="finished", hg=2, ag=1)
        made = ko - timedelta(hours=3)
        _snap(s, 1, made - timedelta(minutes=10), odds=(2.3, 3.4, 3.4))  # before the pick
        _snap(s, 1, ko - timedelta(minutes=60), odds=(2.0, 3.6, 4.2))  # the closing line
        _snap(s, 1, ko - timedelta(minutes=60), book="fanduel", odds=(1.95, 3.5, 4.0))
        _snap(s, 1, ko + timedelta(minutes=5), odds=(1.5, 4.0, 7.0))  # after kickoff: ignored
        pid = _pick(s, 1, made)
    out = settle.run(engine=engine, now=NOW)
    assert out["settled_win"] == 1 and out["with_clv"] == 1
    with session_scope(engine) as s:
        p = s.get(Pick, pid)
        import numpy as np

        from oddsmaker.pricing.devig import devig

        p_close = devig(np.array([[2.0, 3.6, 4.2]]), "shin")[0][0]
        assert p.result == "win" and p.closing_price == 1.95
        assert p.clv == pytest.approx(2.2 * p_close - 1, abs=1e-6)
    assert settle.run(engine=engine, now=NOW) == {"unchanged": 1}  # idempotent


def test_settle_no_clv_without_a_later_snapshot_and_void_on_postponed(engine):
    ko = NOW - timedelta(hours=5)
    with session_scope(engine) as s:
        _match(s, 1, ko, status="finished", hg=0, ag=0)
        _snap(s, 1, ko - timedelta(minutes=60))
        p1 = _pick(s, 1, ko - timedelta(minutes=59))  # made after the final pull
        _match(s, 2, ko, "liv", "eve", status="postponed")
        p2 = _pick(s, 2, ko - timedelta(hours=2))
        _match(s, 3, NOW + timedelta(hours=1), "eve", "ars")
        _pick(s, 3, NOW - timedelta(hours=1))  # not played yet
    settle.run(engine=engine, now=NOW)
    with session_scope(engine) as s:
        a, b = s.get(Pick, p1), s.get(Pick, p2)
        assert (a.result, a.clv) == ("loss", None)
        assert (b.result, b.clv) == ("void", None)


# --- squads refetch -------------------------------------------------------------------------------

def test_squad_refetched_once_before_dropping_a_record():
    from oddsmaker.ingest.squads import Squads
    from oddsmaker.teams import TeamResolver

    class Client:
        def __init__(self):
            self.calls = []

        def get_json(self, path, max_age=None, use_cache=True):
            self.calls.append(use_cache)
            players = [{"team": 1, "first_name": "Bukayo", "second_name": "Saka",
                        "web_name": "Saka"}]
            if not use_cache:  # the network has the new signing
                players.append({"team": 1, "first_name": "New", "second_name": "Signing",
                                "web_name": "Signing"})
            return {"teams": [{"id": 1, "name": "Arsenal"}], "elements": players}

    fpl = Client()
    sq = Squads(fpl, object(), TeamResolver({("fpl", "Arsenal"): "arsenal"},
                                            {"arsenal": "EPL"}))
    assert "New Signing" not in sq.players("EPL", "arsenal")
    assert "New Signing" in sq.refresh("EPL", "arsenal")
    sq.refresh("EPL", "arsenal")
    assert fpl.calls == [True, False]  # one cached read, one refetch, never a second


def test_bundle_refetches_only_once():
    from oddsmaker.agents.team_news import MatchBundle

    calls = []
    m = Match(id=1, league="EPL", season="2627", kickoff_utc=NOW, home_id="ars", away_id="che")
    b = MatchBundle(m, "Arsenal", "Chelsea", squads={"ars": ["Saka"]},
                    refresh=lambda t: calls.append(t) or ["Saka", "New Signing"])
    assert b.refreshed_squad("ars") == ["Saka", "New Signing"]
    b.refreshed_squad("ars")
    assert calls == ["ars"]


# --- page fetch guard ---------------------------------------------------------------------

def test_page_not_loaded_twice_a_day_even_without_cache(engine, tmp_path):
    from oddsmaker.ingest.pages import PlaywrightFetcher

    st = DbState(engine)
    st.set("page_fetch:https://example.org/p", datetime.now(UTC).isoformat())
    f = PlaywrightFetcher(cache_dir=tmp_path / "empty", state=st,
                          robots=type("R", (), {"throttle": None})())
    assert f.fetch("https://example.org/p") is None and f.network_calls == 0


# --- runner ----------------------------------------------------------------------------------

def test_runner_continues_after_a_failed_step_and_exits_1(monkeypatch):
    from oddsmaker.jobs import run as runner

    done = []

    def steps(pipeline, leagues, dry_run):
        def boom():
            raise RuntimeError("source down")
        return [("a", boom), ("b", lambda: done.append("b"))]

    monkeypatch.setattr(runner, "steps_for", steps)
    assert runner.run("daily", dry_run=True) == 1
    assert done == ["b"]


def test_no_clv_from_a_stale_snapshot_far_from_kickoff(engine):
    ko = NOW - timedelta(hours=5)
    with session_scope(engine) as s:
        _match(s, 1, ko, status="finished", hg=1, ag=0)
        made = ko - timedelta(hours=30)
        _snap(s, 1, ko - timedelta(hours=20))  # after the pick but nowhere near kickoff
        pid = _pick(s, 1, made)
    settle.run(engine=engine, now=NOW)
    with session_scope(engine) as s:
        assert (s.get(Pick, pid).result, s.get(Pick, pid).clv) == ("win", None)


def test_only_the_tracked_xg_failure_is_exempt():
    from oddsmaker.jobs.validate import KNOWN_FAILURE_NOTE, Check, is_known_failure

    assert is_known_failure(Check("6. xG coverage >= 95%", "FAIL", 1, f"3%; {KNOWN_FAILURE_NOTE}"))
    assert not is_known_failure(Check("6. xG coverage >= 95%", "FAIL", 1, "80%; understat"))
    assert not is_known_failure(Check("5. duplicates", "FAIL", 1, KNOWN_FAILURE_NOTE))


def test_failed_paid_odds_call_is_counted(engine):
    from oddsmaker.ingest import odds_api
    from oddsmaker.ingest.api import ApiError

    class Client:
        api_key, last_response_headers, last_fetched_at = "k", {}, None

        def get_json(self, *a, **k):
            raise ApiError("odds: timeout")

    g = odds_api.CreditGuard(engine)
    g.remaining, g.used = 400, 10
    with pytest.raises(ApiError):
        odds_api.fetch_odds(Client(), g, "soccer_epl", odds_api.load_bookmakers(), NOW)
    assert g.last_pull("soccer_epl") is not None  # the gate will not retry the window at once
    assert g.spent_this_month(NOW + timedelta(minutes=1)) == 1


def test_refused_odds_pull_fails_the_step(monkeypatch):
    from oddsmaker.jobs import run as runner

    monkeypatch.setattr(runner, "steps_for", lambda p, lg, d: [
        ("odds", lambda: {"refused": "projected monthly use 410 > budget 400"})])
    assert runner.run("tick", ["EPL"], dry_run=True) == 1


def test_site_of_a_host():
    from oddsmaker.ingest.pages import _site

    assert _site("www.sportsmole.co.uk") == "sportsmole.co.uk"
    assert _site("cdn.ads.example.com") == "example.com"


# --- paths when installed outside the checkout (Phase 6 Actions failure) ---------------------

_PATH_PROBE = """
import json, oddsmaker.config as c
from oddsmaker.teams import TEAMS_YAML, load_team_config
from oddsmaker.pricing.params import load_pricing_params
from oddsmaker.ingest.odds_api import load_bookmakers
from oddsmaker.agents.team_news import load_news_sources
load_team_config(); load_pricing_params(); load_bookmakers(); load_news_sources()
print(json.dumps({"pkg": c.__file__, "root": str(c.REPO_ROOT), "teams": str(TEAMS_YAML)}))
"""


def _run_installed_copy(tmp_path, cwd, env_extra=None):
    """Import a copy of the package from a fake site-packages (like `pip install .` on a
    GitHub runner), from working directory ``cwd``."""
    import os
    import shutil
    import subprocess
    import sys
    from pathlib import Path

    src = Path(__file__).resolve().parents[1] / "src" / "oddsmaker"
    site = tmp_path / "lib" / "python3.12" / "site-packages"
    shutil.copytree(src, site / "oddsmaker", ignore=shutil.ignore_patterns("__pycache__"))
    env = {k: v for k, v in os.environ.items() if k not in ("ODDSMAKER_HOME", "PYTHONPATH")}
    env.update({"PYTHONPATH": str(site), **(env_extra or {})})
    out = subprocess.run([sys.executable, "-c", _PATH_PROBE], cwd=cwd, env=env,
                         capture_output=True, text=True, timeout=120)
    assert out.returncode == 0, out.stderr[-2000:]
    return json.loads(out.stdout.strip().splitlines()[-1]), site


def test_config_paths_resolve_when_installed_into_site_packages(tmp_path):
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    got, site = _run_installed_copy(tmp_path, cwd=repo)
    assert Path(got["pkg"]).is_relative_to(site)  # really the installed copy
    assert Path(got["root"]) == repo
    assert Path(got["teams"]) == repo / "config" / "teams.yaml"
    # from a sub-folder of the checkout too
    got, _ = _run_installed_copy(tmp_path / "again", cwd=repo / "docs")
    assert Path(got["root"]) == repo


def test_oddsmaker_home_overrides_the_project_root(tmp_path):
    from pathlib import Path

    repo = Path(__file__).resolve().parents[1]
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    got, _ = _run_installed_copy(tmp_path, cwd=elsewhere, env_extra={"ODDSMAKER_HOME": str(repo)})
    assert Path(got["root"]) == repo
