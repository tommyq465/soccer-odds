"""Phase 4 live ingest: API client etiquette, credit guard, parsers, idempotent writers."""

from datetime import UTC, date, datetime, timedelta

import pytest
import requests
from sqlalchemy import select

from oddsmaker.db.append_only import AppendOnlyError, insert_lineups, insert_odds_snapshots
from oddsmaker.db.models import Injury, Lineup, Match, OddsSnapshot, Team
from oddsmaker.db.schema import add_missing_columns, create_all
from oddsmaker.db.session import get_engine, session_scope
from oddsmaker.ingest import fixtures, fpl_injuries, kalshi, lineups, odds_api
from oddsmaker.ingest.api import ApiClient, ApiError, RateLimitHeaders
from oddsmaker.ingest.common import find_match, snapshot_kind, upsert_fixtures
from oddsmaker.teams import TeamResolver

NOW = datetime(2026, 11, 19, 12, 0, tzinfo=UTC)
KO = NOW + timedelta(hours=27)


# --- fixtures ----------------------------------------------------------------------------------

@pytest.fixture
def engine(tmp_path):
    eng = get_engine(f"sqlite:///{(tmp_path / 't.db').as_posix()}")
    create_all(eng)
    with session_scope(eng) as s:
        s.add_all([Team(id=t, name=t.title(), league="EPL") for t in ("ars", "che", "liv")])
        s.flush()
        s.add(Match(id=1, league="EPL", season="2627", kickoff_utc=KO, home_id="ars",
                    away_id="che", status="scheduled"))
    return eng


@pytest.fixture
def resolver():
    lookup = {}
    for src in ("fdorg", "espn", "odds_api", "kalshi", "fpl"):
        lookup[(src, "Arsenal")] = "ars"
        lookup[(src, "Chelsea")] = "che"
        lookup[(src, "Liverpool")] = "liv"
    return TeamResolver(lookup, {"ars": "EPL", "che": "EPL", "liv": "EPL"})


class FakeResp:
    def __init__(self, status=200, body=b"{}", headers=None):
        self.status_code, self.content = status, body
        self.text = body.decode()
        self.ok = status < 400
        self.headers = requests.structures.CaseInsensitiveDict(headers or {})

    def json(self):
        import json
        return json.loads(self.content)


class FakeSession:
    def __init__(self, responses):
        self.responses, self.calls, self.headers = list(responses), [], {}

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, dict(params or {}), dict(headers or {})))
        r = self.responses.pop(0)
        if isinstance(r, Exception):
            raise r
        return r


def client(tmp_path, responses, **kw):
    return ApiClient("https://api.example", "ex", interval=0.0, cache_dir=tmp_path / "cache",
                     session=FakeSession(responses), **kw)


# --- API client --------------------------------------------------------------------------------

def test_secrets_never_reach_cache_names_or_errors(tmp_path):
    c = client(tmp_path, [FakeResp(500, b'{"msg": "bad key SECRET123"}')],
               secret_params=("apiKey",))
    path = c.cache_path("/odds", {"apiKey": "SECRET123", "markets": "h2h"})
    assert "SECRET123" not in str(path)
    assert path == c.cache_path("/odds", {"apiKey": "OTHER", "markets": "h2h"})
    with pytest.raises(ApiError) as exc:
        c.get_json("/odds", {"apiKey": "SECRET123"}, use_cache=False)
    assert "SECRET123" not in str(exc.value)


def test_network_exception_text_is_not_leaked(tmp_path):
    c = client(tmp_path, [requests.ConnectionError("https://x?apiKey=SECRET123 failed")],
               secret_params=("apiKey",))
    with pytest.raises(ApiError) as exc:
        c.get_json("/odds", {"apiKey": "SECRET123"}, use_cache=False)
    assert "SECRET123" not in str(exc.value)


def test_cache_hit_skips_network_and_reports_fetch_time(tmp_path):
    c = client(tmp_path, [FakeResp(body=b'{"a": 1}')])
    assert c.get_json("/x", max_age=timedelta(hours=1)) == {"a": 1}
    first = c.last_fetched_at
    assert c.get_json("/x", max_age=timedelta(hours=1)) == {"a": 1}
    assert c.network_calls == 1
    assert abs((c.last_fetched_at - first).total_seconds()) < 2


def test_rate_limit_headers_wait_for_reset_when_budget_is_used_up(tmp_path):
    slept = []
    rl = RateLimitHeaders(sleep=slept.append)
    hdr = {"X-Requests-Available-Minute": "1", "X-RequestCounter-Reset": "20"}
    c = client(tmp_path, [FakeResp(body=b"{}", headers=hdr), FakeResp(body=b"{}")],
               rate_limit=rl)
    c.get_json("/a", use_cache=False)
    assert slept == []
    c.get_json("/b", use_cache=False)
    assert len(slept) == 1 and 19 <= slept[0] <= 21.5


def test_rate_limit_429_backs_off_and_retries(tmp_path):
    slept = []
    rl = RateLimitHeaders(sleep=slept.append)
    c = client(tmp_path, [FakeResp(429, b'{"message": "slow down"}',
                                   {"X-RequestCounter-Reset": "5"}),
                          FakeResp(body=b'{"ok": true}', headers={
                              "X-Requests-Available-Minute": "9"})], rate_limit=rl)
    assert c.get_json("/m", use_cache=False) == {"ok": True}
    assert c.network_calls == 2 and len(slept) == 1 and 4 <= slept[0] <= 6.5


# --- schema ------------------------------------------------------------------------------------

def test_spread_columns_are_added_to_an_old_table(tmp_path):
    from sqlalchemy import inspect, text
    eng = get_engine(f"sqlite:///{(tmp_path / 'old.db').as_posix()}")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE odds_snapshots (id INTEGER PRIMARY KEY, home FLOAT)"))
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE predictions (id INTEGER PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE picks (id INTEGER PRIMARY KEY)"))
    assert add_missing_columns(eng) == ["odds_snapshots.spread_home",
                                        "odds_snapshots.spread_draw",
                                        "odds_snapshots.spread_away",
                                        "predictions.sharp_source",
                                        "predictions.sharp_taken_at",
                                        "picks.sharp_source", "picks.sharp_taken_at",
                                        "picks.p_sharp",
                                        *(f"predictions.p_{m}_{o}" for m in ("elo", "dc")
                                          for o in "hda"),
                                        "picks.rules_version"]
    assert add_missing_columns(eng) == []
    cols = {c["name"] for c in inspect(eng).get_columns("odds_snapshots")}
    assert {"spread_home", "spread_draw", "spread_away"} <= cols


def test_lineups_are_append_only(engine):
    row = dict(match_id=1, team_id="ars", player="P", player_ref="7", position="G",
               starter=True, formation="4-3-3", source="espn", taken_at=NOW)
    with session_scope(engine) as s:
        assert insert_lineups(s, [row]) == 1
        assert insert_lineups(s, [{**row, "position": "D"}]) == 0
    with pytest.raises(AppendOnlyError), session_scope(engine) as s:
        s.scalars(select(Lineup)).first().starter = False


# --- fixtures ----------------------------------------------------------------------------------

def test_date_chunks_respect_exclusive_date_to_and_10_day_cap():
    chunks = list(fixtures.date_chunks(date(2026, 11, 18), date(2026, 11, 29)))
    assert chunks == [(date(2026, 11, 18), date(2026, 11, 28)),
                      (date(2026, 11, 28), date(2026, 11, 30))]
    assert all((b - a).days <= 10 for a, b in chunks)


def _fd(mid, status, home="Arsenal FC", away="Chelsea FC", utc="2026-11-20T15:00:00Z", ft=None):
    return {"id": mid, "utcDate": utc, "status": status, "competition": {"code": "PL"},
            "season": {"startDate": "2026-08-15"}, "homeTeam": {"name": home},
            "awayTeam": {"name": away}, "score": {"fullTime": ft or {"home": None, "away": None}}}


def test_parse_fdorg_maps_statuses_and_scores():
    res = TeamResolver({("fdorg", "Arsenal FC"): "ars", ("fdorg", "Chelsea FC"): "che",
                        ("fdorg", "Liverpool FC"): "liv"}, {"ars": "EPL", "che": "EPL",
                                                            "liv": "EPL"})
    raw = [_fd(1, "TIMED"), _fd(2, "POSTPONED", away="Liverpool FC"),
           _fd(3, "FINISHED", home="Liverpool FC", ft={"home": 2, "away": 1}),
           _fd(4, "TIMED", home="Unknown FC")]
    out = fixtures.parse_fdorg(raw, res)
    assert [(f.status, f.season, f.home_goals) for f in out] == [
        ("scheduled", "2627", None), ("postponed", "2627", None), ("finished", "2627", 2)]
    assert res.unmapped  # Unknown FC reported, not guessed


def test_cross_check_flags_postponement_and_kickoff_mismatch():
    ko = datetime(2026, 11, 20, 15, 0, tzinfo=UTC)
    fx = [fixtures.Fixture("EPL", "2627", ko, "ars", "che", "scheduled"),
          fixtures.Fixture("EPL", "2627", ko, "liv", "ars", "scheduled")]
    espn = [{"home_id": "ars", "away_id": "che", "kickoff_utc": ko, "status_name":
             "STATUS_POSTPONED", "espn_id": "1"},
            {"home_id": "liv", "away_id": "ars", "kickoff_utc": ko + timedelta(hours=2),
             "status_name": "STATUS_SCHEDULED", "espn_id": "2"}]
    stats = fixtures.cross_check(fx, espn, "EPL")
    assert fx[0].status == "postponed" and fx[1].status == "scheduled"
    assert stats == {"matched": 2, "postponed_by_espn": 1, "kickoff_mismatch": 1}


def test_upsert_fixtures_never_clears_scores_or_shots(engine):
    with session_scope(engine) as s:
        m = s.get(Match, 1)
        m.home_goals, m.away_goals, m.home_shots, m.status = 2, 0, 11, "finished"
    with session_scope(engine) as s:
        upsert_fixtures(s, [{"league": "EPL", "season": "2627", "kickoff_utc": KO,
                             "home_id": "ars", "away_id": "che", "status": "finished",
                             "home_goals": None, "away_goals": None}])
    with session_scope(engine) as s:
        m = s.get(Match, 1)
        assert (m.home_goals, m.away_goals, m.home_shots) == (2, 0, 11)


def test_upsert_fixtures_moves_kickoff_and_status(engine):
    new_ko = KO + timedelta(days=3)
    with session_scope(engine) as s:
        ids = upsert_fixtures(s, [{"league": "EPL", "season": "2627", "kickoff_utc": new_ko,
                                   "home_id": "ars", "away_id": "che", "status": "postponed"}])
    assert ids == {("EPL", "2627", "ars", "che"): 1}
    with session_scope(engine) as s:
        m = s.get(Match, 1)
        assert (m.kickoff_utc, m.status) == (new_ko, "postponed")
        assert find_match(s, "EPL", "che", "ars", new_ko, either_order=True).id == 1
        assert find_match(s, "EPL", "ars", "che", new_ko + timedelta(days=5)) is None


def test_oldest_unfinished_widens_the_results_window(engine):
    """A match still 'scheduled' days after kickoff (missed daily runs) is pulled back into the
    fixtures window so its result arrives; finished or very old matches are not (Phase 8)."""
    with session_scope(engine) as s:
        assert fixtures.oldest_unfinished(s, ["EPL"], KO - timedelta(days=1)) is None
        m = s.get(Match, 1)
        m.kickoff_utc = NOW - timedelta(days=8)  # still status 'scheduled'
    with session_scope(engine) as s:
        assert fixtures.oldest_unfinished(s, ["EPL"], NOW) == (NOW - timedelta(days=8)).date()
        assert fixtures.oldest_unfinished(s, ["LALIGA"], NOW) is None
        assert fixtures.oldest_unfinished(s, ["EPL"], NOW, lookback_days=7) is None
        s.get(Match, 1).status = "finished"
    with session_scope(engine) as s:
        assert fixtures.oldest_unfinished(s, ["EPL"], NOW) is None


# --- The Odds API --------------------------------------------------------------------------------

def test_bookmakers_config_keeps_calls_at_one_credit():
    bm = odds_api.load_bookmakers()
    assert bm.sharp == "pinnacle" and len(bm.keys) <= 10 and len(bm.books) <= 9


def test_bookmakers_config_rejects_more_than_10_keys(tmp_path):
    p = tmp_path / "b.yaml"
    p.write_text("sharp: pinnacle\nbooks: [" + ", ".join(f"b{i}" for i in range(10)) + "]\n")
    with pytest.raises(ValueError):
        odds_api.load_bookmakers(p)


def _guard_engine(tmp_path):
    eng = get_engine(f"sqlite:///{(tmp_path / 'guard.db').as_posix()}")
    create_all(eng)
    return eng


def _guard(tmp_path, remaining=400, used=100):
    g = odds_api.CreditGuard(_guard_engine(tmp_path))
    g.remaining, g.used = remaining, used
    return g


def test_guard_refuses_below_50_remaining(tmp_path):
    with pytest.raises(odds_api.BudgetRefused):
        _guard(tmp_path, remaining=49).check(1, NOW)


def test_guard_refuses_over_monthly_budget(tmp_path):
    with pytest.raises(odds_api.BudgetRefused):
        _guard(tmp_path, used=400).check(1, NOW)
    _guard(tmp_path, used=399).check(1, NOW)


def test_guard_refuses_when_pace_projects_past_budget(tmp_path):
    g = _guard(tmp_path)
    mid_month = datetime(2026, 11, 15, 0, 0, tzinfo=UTC)  # ~47% of November elapsed
    from oddsmaker.db.models import OddsApiUsage

    with session_scope(g.engine) as s:
        s.add_all([OddsApiUsage(ts=datetime(2026, 11, 1 + i % 9, 10, tzinfo=UTC),
                                endpoint="odds", sport="soccer_epl", status=200, last=1)
                   for i in range(190)])
    with pytest.raises(odds_api.BudgetRefused, match="projected"):
        g.check(1, mid_month)


def test_guard_refuses_when_remaining_unknown(tmp_path):
    with pytest.raises(odds_api.BudgetRefused):
        odds_api.CreditGuard(_guard_engine(tmp_path)).check(1, NOW)


def test_guard_records_headers_to_usage_log(tmp_path):
    eng = _guard_engine(tmp_path)
    g = odds_api.CreditGuard(eng)
    g.record("odds", "soccer_epl", {"X-Requests-Remaining": "480", "x-requests-used": "20",
                                    "x-requests-last": "1"}, 200, NOW)
    assert (g.remaining, g.used) == (480, 20)
    g2 = odds_api.CreditGuard(eng)  # a fresh runner: the state comes from the database
    g2.load_state()
    assert (g2.remaining, g2.used) == (480, 20)
    assert g2.spent_this_month(NOW) == 1


def _event(home="Arsenal", away="Chelsea", ko=KO, books=None):
    books = books if books is not None else [
        {"key": "pinnacle", "markets": [{"key": "h2h", "outcomes": [
            {"name": home, "price": 2.1}, {"name": away, "price": 3.6},
            {"name": "Draw", "price": 3.5}]}]},
        {"key": "fanduel", "markets": [{"key": "h2h", "outcomes": [
            {"name": home, "price": 2.05}, {"name": away, "price": 3.4}]}]},  # incomplete
        {"key": "unibet", "markets": [{"key": "h2h", "outcomes": []}]},  # not ours
    ]
    return {"home_team": home, "away_team": away, "commence_time": ko.isoformat(),
            "bookmakers": books}


def test_parse_odds_keeps_complete_triplets_from_our_books(resolver):
    bm = odds_api.Bookmakers("pinnacle", ("fanduel",))
    rows = odds_api.parse_odds([_event()], "EPL", resolver, bm)
    assert [(r["bookmaker"], r["home"], r["draw"], r["away"]) for r in rows] == [
        ("pinnacle", 2.1, 3.5, 3.6)]


def test_pull_reason_opening_then_one_pre_close_per_window(engine, resolver):
    events = [_event()]
    with session_scope(engine) as s:
        r = odds_api.pull_reason
        assert r(s, "EPL", events, resolver, NOW, "auto").startswith("opening")
        far = NOW - timedelta(hours=100)  # kickoff is 127 h away: no paid call
        assert r(s, "EPL", events, resolver, far, "auto") is None
        insert_odds_snapshots(s, [dict(match_id=1, source="odds_api", bookmaker="pinnacle",
                                       kind="opening", taken_at=NOW, home=2.1, draw=3.5,
                                       away=3.6)])
        assert r(s, "EPL", events, resolver, NOW, "auto", last_pull=NOW) is None
        # 30-min cron ticks: only the one 45-75 min before kickoff pulls.
        ticks = [KO - timedelta(minutes=m) for m in (120, 90, 60, 30)]
        assert [r(s, "EPL", events, resolver, t, "auto", last_pull=NOW) is not None
                for t in ticks] == [False, False, True, False]
        t60 = KO - timedelta(minutes=60)
        assert r(s, "EPL", events, resolver, t60, "auto",
                 last_pull=t60 - timedelta(minutes=10)) is None  # league pulled recently
        assert snapshot_kind(s, 1, "odds_api") == "pre_close"
        assert snapshot_kind(s, 1, "kalshi") == "opening"


def test_unpriced_match_cannot_burn_credits(engine, resolver):
    """Books never list the match: at most one opening call per league per 24 h."""
    events = [_event(books=[])]
    with session_scope(engine) as s:
        calls, last = 0, None
        t = NOW
        while t < KO - timedelta(hours=2):  # every 30-min tick until 2 h before kickoff
            if odds_api.pull_reason(s, "EPL", events, resolver, t, "auto", last):
                calls, last = calls + 1, t
            t += timedelta(minutes=30)
    assert calls == 2  # 25 h of ticks -> two openings, not ~50


def test_last_league_pull_reads_log_and_db(engine, tmp_path):
    g = odds_api.CreditGuard(engine)
    with session_scope(engine) as s:
        assert odds_api.last_league_pull(s, "EPL", g, "soccer_epl") is None
        g.record("odds", "soccer_epl", {"x-requests-remaining": "400"}, 200, NOW)
        g.record("odds", "soccer_italy_serie_a", {}, 200, NOW + timedelta(hours=1))
        assert odds_api.last_league_pull(s, "EPL", g, "soccer_epl") == NOW
        later = NOW + timedelta(hours=3)
        insert_odds_snapshots(s, [dict(match_id=1, source="odds_api", bookmaker="pinnacle",
                                       kind="opening", taken_at=later, home=2.1, draw=3.5,
                                       away=3.6)])
        assert odds_api.last_league_pull(s, "EPL", g, "soccer_epl") == later


def test_client_repr_hides_token(tmp_path):
    c = client(tmp_path, [], headers={"X-Auth-Token": "TOKEN123"})
    assert "TOKEN123" not in repr(c)


# --- Kalshi --------------------------------------------------------------------------------------

def _mkt(side, bid, ask):
    return {"yes_sub_title": side, "status": "active", "yes_bid_dollars": bid,
            "yes_ask_dollars": ask}


def test_kalshi_quote_and_ticker_date():
    assert kalshi.quote(_mkt("x", "0.70", "0.71")) == pytest.approx((0.705, 0.01))
    assert kalshi.quote(_mkt("x", "0.00", "0.03")) is None  # one-sided
    assert kalshi.quote(_mkt("x", None, "0.50")) is None
    assert kalshi.ticker_date("KXEPLGAME-26NOV21MCIFUL") == date(2026, 11, 21)
    assert kalshi.ticker_date("garbage") is None


def test_kalshi_skips_event_with_a_wide_spread(resolver):
    from collections import Counter
    ev = {"event_ticker": "KXEPLGAME-26NOV20ARSCHE", "title": "Arsenal vs Chelsea",
          "markets": [_mkt("Arsenal", "0.50", "0.51"), _mkt("Chelsea", "0.20", "0.21"),
                      _mkt("Tie", "0.25", "0.32")]}
    stats = Counter()
    assert kalshi.parse_event(ev, "EPL", resolver, 0.06, stats) is None
    assert stats["spread_too_wide"] == 1
    ev["markets"][2] = _mkt("Tie", "0.27", "0.33")  # exactly 6 cents is allowed
    p = kalshi.parse_event(ev, "EPL", resolver, 0.06, stats)
    assert p["team_ids"] == ["ars", "che"] and p["quotes"]["Tie"][1] == pytest.approx(0.06)


def test_kalshi_same_as_latest(engine):
    row = dict(match_id=1, source="kalshi", bookmaker="kalshi", kind="opening", taken_at=NOW,
               home=2.0, draw=3.5, away=4.0, spread_home=0.01, spread_draw=0.02,
               spread_away=0.01)
    with session_scope(engine) as s:
        assert not kalshi.same_as_latest(s, row)
        insert_odds_snapshots(s, [row])
        assert kalshi.same_as_latest(s, {**row, "taken_at": NOW + timedelta(minutes=30)})
        assert not kalshi.same_as_latest(s, {**row, "spread_draw": 0.03})
        stored = s.scalars(select(OddsSnapshot)).one()
        assert stored.spread_draw == 0.02


# --- lineups / FPL ---------------------------------------------------------------------------

def _roster(team, n_start):
    return {"team": {"displayName": team}, "formation": "4-3-3", "roster": [
        {"starter": i < n_start, "athlete": {"id": i, "displayName": f"{team} {i}"},
         "position": {"abbreviation": "M"}} for i in range(18)]}


def test_lineups_only_confirmed_with_11_starters(resolver):
    summary = {"rosters": [_roster("Arsenal", 11), _roster("Chelsea", 0)]}
    out = lineups.parse_rosters(summary, "EPL", resolver)
    assert list(out) == ["ars"]
    assert sum(p["starter"] for p in out["ars"]["players"]) == 11
    assert len(out["ars"]["players"]) == 18


def test_fpl_status_mapping():
    m = fpl_injuries.map_player
    now = datetime(2026, 11, 27, 12, tzinfo=UTC)
    ko = datetime(2026, 11, 29, 15, tzinfo=UTC)
    assert m({"status": "a", "news": ""}, ko, now) == ("available", None, None)
    assert m({"status": "d", "news": "Knock - 50% chance of playing",
              "chance_of_playing_next_round": 50}, ko, now) == (
        "doubtful", "Knock - 50% chance of playing (chance of playing next round: 50%)", None)
    assert m({"status": "i", "news": "Hamstring injury - Expected back 30 Nov",
              "chance_of_playing_next_round": 0}, ko, now) == (
        "out", "Hamstring injury - Expected back 30 Nov (chance of playing next round: 0%)",
        "30 Nov")
    assert m({"status": "s", "news": "Suspended until 5 Dec"}, ko, now)[::2] == ("out", "5 Dec")
    assert m({"status": "u", "news": "Has joined Lyon on loan for the rest of the season"},
             ko, now) is None
    assert m({"status": "u", "news": "Has departed the club as a free agent."}, ko, now) is None
    assert m({"status": "u", "news": "Has returned to Getafe CF"}, ko, now) is None
    assert m({"status": "u", "news": "Personal reasons"}, ko, now)[0] == "out"


def test_fpl_doubtful_with_a_return_after_kickoff_is_out():
    """Owner rule 2026-11-28: 0% chance, or a return date after kickoff, means out."""
    m = fpl_injuries.map_player
    now = datetime(2026, 11, 27, 12, tzinfo=UTC)
    p = {"status": "d", "news": "Calf injury - Expected back 2 Dec",
         "chance_of_playing_next_round": 25}
    assert m(p, datetime(2026, 11, 29, 15, tzinfo=UTC), now)[0] == "out"   # back after kickoff
    assert m(p, datetime(2026, 12, 3, 20, tzinfo=UTC), now)[0] == "doubtful"  # back before it
    assert m({**p, "chance_of_playing_next_round": 0}, datetime(2026, 12, 9, tzinfo=UTC),
             now)[0] == "out"
    # year rollover: "2 Jan" seen in late November is next January
    assert fpl_injuries.return_date("Expected back 2 Jan", now).year == 2027


def test_departed_player_already_logged_gets_one_closing_row(engine, monkeypatch):
    """A player stored as injured who then leaves the club: one current 'out' row with
    importance, then nothing; departed players never seen before are skipped."""
    from oddsmaker.ingest.fpl_injuries import SOURCE_URL
    payload = {"teams": [{"id": 1, "name": "Arsenal"}], "elements": [
        {"team": 1, "status": "i", "news": "Knee injury", "chance_of_playing_next_round": 0,
         "first_name": "A", "second_name": "B", "web_name": "B", "starts": 0},
        {"team": 1, "status": "u", "news": "Has joined Lyon on loan for the season",
         "chance_of_playing_next_round": 0, "first_name": "C", "second_name": "D",
         "web_name": "D", "starts": 1}]}

    class FakeClient:
        network_calls = 0

        def get_json(self, *a, **k):
            return payload

    monkeypatch.setattr(fpl_injuries, "make_client", lambda: FakeClient())
    monkeypatch.setattr(fpl_injuries.TeamResolver, "from_config",
                        classmethod(lambda cls: TeamResolver({("fpl", "Arsenal"): "ars"},
                                                             {"ars": "EPL"})))
    monkeypatch.setattr(fpl_injuries, "sync_teams", lambda s: None)
    assert fpl_injuries.ingest(engine=engine, now=NOW)["new_records"] == 1  # only A B
    payload["elements"][0].update(status="u", news="Has departed the club as a free agent.")
    assert fpl_injuries.ingest(engine=engine, now=NOW + timedelta(hours=1))["new_records"] == 1
    assert fpl_injuries.ingest(engine=engine, now=NOW + timedelta(hours=2))["new_records"] == 0
    with session_scope(engine) as s:
        rows = s.scalars(select(Injury).where(Injury.source_url == SOURCE_URL)
                         .order_by(Injury.id)).all()
        assert [(r.player, r.status, r.importance) for r in rows] == [
            ("A B", "out", "fringe"), ("A B", "out", "fringe")]
        assert "departed" in rows[-1].reason


def test_fpl_importance_from_starts():
    imp = fpl_injuries.importance
    assert [imp({"starts": s}, 12) for s in (12, 8, 3, 0)] == ["key", "key", "rotation",
                                                              "fringe"]
    assert imp({"starts": 0}, 0) is None


def test_fpl_ingest_is_a_change_log(engine, monkeypatch):
    payload = {"teams": [{"id": 1, "name": "Arsenal"}],
               "elements": [{"team": 1, "status": "i", "news": "Ankle",
                             "chance_of_playing_next_round": 0, "first_name": "A",
                             "second_name": "B", "web_name": "B"}]}

    class FakeClient:
        network_calls = 0

        def get_json(self, *a, **k):
            return payload

    monkeypatch.setattr(fpl_injuries, "make_client", FakeClient)
    monkeypatch.setattr(fpl_injuries.TeamResolver, "from_config",
                        classmethod(lambda cls: TeamResolver({("fpl", "Arsenal"): "ars"},
                                                             {"ars": "EPL"})))
    monkeypatch.setattr(fpl_injuries, "sync_teams", lambda s: None)
    assert fpl_injuries.ingest(engine=engine, now=NOW)["new_records"] == 1
    assert fpl_injuries.ingest(engine=engine, now=NOW)["new_records"] == 0
    payload["elements"][0].update(status="a", news="", chance_of_playing_next_round=None)
    assert fpl_injuries.ingest(engine=engine, now=NOW + timedelta(hours=1))["new_records"] == 1
    with session_scope(engine) as s:
        rows = s.scalars(select(Injury).order_by(Injury.id)).all()
        assert [(r.status, r.match_id, r.applied, r.source) for r in rows] == [
            ("out", 1, True, "fpl"), ("available", 1, True, "fpl")]


def test_component_columns_are_added_nullable_and_keep_existing_rows(tmp_path):
    """The 2026-11-28 migration: an old predictions table keeps its rows, which read NULL."""
    from sqlalchemy import inspect, text
    eng = get_engine(f"sqlite:///{(tmp_path / 'old.db').as_posix()}")
    with eng.begin() as conn:
        conn.execute(text("CREATE TABLE predictions (id INTEGER PRIMARY KEY, p_model_h FLOAT, "
                          "sharp_source VARCHAR(32), sharp_taken_at DATETIME)"))
        conn.execute(text("INSERT INTO predictions (id, p_model_h) VALUES (1, 0.4)"))
    added = add_missing_columns(eng)
    assert added == [f"predictions.p_{m}_{o}" for m in ("elo", "dc") for o in "hda"]
    cols = {c["name"]: c for c in inspect(eng).get_columns("predictions")}
    assert all(cols[f"p_{m}_{o}"]["nullable"] for m in ("elo", "dc") for o in "hda")
    with eng.connect() as conn:
        assert conn.execute(text("SELECT p_model_h, p_elo_h, p_dc_a FROM predictions")).one() \
            == (0.4, None, None)
