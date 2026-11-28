"""Phase 5 agents on saved sample data with a mocked LLM (no network, no API key).

tests/data/agents/ holds a synthetic team-news page, an index page and the scripted LLM replies.
"""

import json
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pandas as pd
import pytest
from sqlalchemy import select

from oddsmaker.agents import data_qa, review, team_news
from oddsmaker.agents.llm import LLM, LLMError, RawReply, output_schema, ungrounded_numbers
from oddsmaker.db.append_only import insert_lineups, insert_odds_snapshots
from oddsmaker.db.models import (
    Injury,
    Match,
    NewsHold,
    Pick,
    PickExplanation,
    Prediction,
    Team,
)
from oddsmaker.db.schema import create_all
from oddsmaker.db.session import get_engine, session_scope
from oddsmaker.features import live
from oddsmaker.ingest.fpl_injuries import SOURCE_URL as FPL_URL
from oddsmaker.ingest.pages import PageText
from oddsmaker.jobs import price_upcoming as pu
from oddsmaker.jobs.validate import Check
from oddsmaker.pricing import news_hold
from oddsmaker.pricing.params import PricingParams
from oddsmaker.teams import load_team_config

DATA = Path(__file__).parent / "data" / "agents"
NOW = datetime(2026, 11, 20, 12, 0, tzinfo=UTC)
KO = NOW + timedelta(hours=27)
PAGE_URL = "https://news.example.org/football/arsenal-vs-chelsea-team-news"
INDEX_URL = "https://news.example.org/premier-league/previews/"


@pytest.fixture(autouse=True)
def no_squad_network(monkeypatch):
    """Tests never fetch squads; a test that needs them passes ``squads=`` explicitly."""
    import oddsmaker.ingest.squads as sq

    class Unknown:
        def players(self, league, team_id):
            return None

    monkeypatch.setattr(sq, "Squads", Unknown)


class FakeSquads:
    def __init__(self, squads):
        self.squads = squads

    def players(self, league, team_id):
        return self.squads.get(team_id)


# --- fakes -----------------------------------------------------------------------------------

class FakeProvider:
    """Replays scripted replies (strings, or callables of the request) and records requests."""

    name = "anthropic"

    def __init__(self, *replies):
        self.replies = list(replies)
        self.requests = []

    def complete(self, model, system, messages, schema, max_tokens):
        self.requests.append({"system": system, "messages": [dict(m) for m in messages],
                              "schema": schema})
        r = self.replies.pop(0)
        text = r(messages) if callable(r) else r
        return RawReply(text, input_tokens=1000, output_tokens=200, stop_reason="end_turn")


def fake_llm(*replies, tmp_path=None):
    return LLM(FakeProvider(*replies), "claude-haiku-5-5",
               usage_log=(tmp_path / "usage.jsonl") if tmp_path else None)


class FakeFetcher:
    def __init__(self):
        self.urls = []

    def fetch(self, url):
        self.urls.append(url)
        if url == INDEX_URL:
            d = json.loads((DATA / "news_index.json").read_text(encoding="utf-8"))
            return PageText(d["url"], d["text"], d["links"], NOW)
        if url == PAGE_URL:
            return PageText(url, (DATA / "news_page.txt").read_text(encoding="utf-8"), [], NOW)
        return None


SOURCES = [team_news.NewsSource(name="sample previews", leagues=["EPL"], url=INDEX_URL,
                                kind="index", max_links=2, approved_on="2026-11-20",
                                section_start="^Team News$", section_end="^We say")]


def test_index_links_stay_on_the_approved_host_and_sportsbooks_are_refused(tmp_path):
    from oddsmaker.ingest.pages import PlaywrightFetcher, is_sportsbook

    class Index(FakeFetcher):
        def fetch(self, url):
            self.urls.append(url)
            if url == INDEX_URL:
                return PageText(url, "", [
                    {"text": "Arsenal vs Chelsea odds", "href": "https://sportsbook.fanduel.com/"
                     "arsenal-vs-chelsea"},
                    {"text": "Arsenal vs Chelsea", "href": "https://other.example.com/a-v-c"}],
                    NOW)
            return None

    f = Index()
    m = Match(id=1, league="EPL", season="2627", kickoff_utc=KO, home_id="arsenal",
              away_id="chelsea")
    assert team_news.page_evidence(SOURCES, m, ["Arsenal"], ["Chelsea"], f) == []
    assert f.urls == [INDEX_URL]
    assert is_sportsbook("https://sportsbook.fanduel.com/x") and not is_sportsbook(PAGE_URL)
    assert PlaywrightFetcher(cache_dir=tmp_path).fetch("https://www.bet365.com/") is None


def test_failed_page_is_not_retried_for_a_day(tmp_path):
    from oddsmaker.ingest.pages import PlaywrightFetcher

    class Robots:
        throttle = None
        calls = 0

        def check_robots(self, url):
            Robots.calls += 1
            raise RuntimeError("robots.txt returned 500")

    f = PlaywrightFetcher(cache_dir=tmp_path, robots=Robots())
    assert f.fetch(PAGE_URL) is None and f.fetch(PAGE_URL) is None
    assert Robots.calls == 1 and f.network_calls == 0


def params(**kw):
    base = dict(model_version="blend-v1", p_model="elo_dc_avg", w=0.0, min_ev=0.03,
                max_gap=0.08, devig="shin", train_seasons=["2021"], price_book="market_max")
    return PricingParams(**{**base, **kw})


def snap(mid, source, book, taken, h, d, a, kind="pre_close"):
    return dict(match_id=mid, source=source, bookmaker=book, kind=kind, taken_at=taken,
                home=h, draw=d, away=a)


@pytest.fixture
def engine(tmp_path):
    eng = get_engine(f"sqlite:///{(tmp_path / 't.db').as_posix()}")
    create_all(eng)
    with session_scope(eng) as s:
        s.add_all([Team(id="arsenal", name="Arsenal", league="EPL"),
                   Team(id="chelsea", name="Chelsea", league="EPL")])
        s.flush()
        s.add(Match(id=1, league="EPL", season="2627", kickoff_utc=KO, home_id="arsenal",
                    away_id="chelsea", status="scheduled"))
    return eng


@pytest.fixture
def priced(engine, monkeypatch):
    """A live value bet on Arsenal at fanduel 2.20, judged by Pinnacle taken at NOW - 1 h."""
    with session_scope(engine) as s:
        insert_odds_snapshots(s, [
            snap(1, "odds_api", "pinnacle", NOW - timedelta(hours=1), 2.02, 3.62, 3.92, "opening"),
            snap(1, "odds_api", "fanduel", NOW - timedelta(hours=1), 2.20, 3.30, 3.50, "opening"),
        ])
    monkeypatch.setattr(pu, "load_pricing_params", lambda: params())
    monkeypatch.setattr(pu, "league_model_probabilities", lambda e, lg, c, h, pm: live.ModelOutput(
        {1: (0.5, 0.25, 0.25)} if lg == "EPL" else {}, {"elo": "elo-v1"}, 1000))
    out = pu.run(leagues=["EPL"], engine=engine, now=NOW)
    assert out["new_picks"] == 1
    return engine


# --- llm.py ----------------------------------------------------------------------------------

def test_llm_retries_with_feedback_and_logs_cost(tmp_path):
    from pydantic import BaseModel

    class Out(BaseModel):
        n: int

    llm = fake_llm("not json", '{"n": "x"}', '{"n": 3}', '{"n": 4}', tmp_path=tmp_path)
    res = llm.ask("t", "sys", "q", Out, check=lambda o: [] if o.n == 4 else ["n must be 4"],
                  max_attempts=4)
    assert res.value.n == 4 and res.attempts == 4
    reqs = llm.provider.requests
    assert "Your reply was rejected" in reqs[1]["messages"][-1]["content"]
    assert "n must be 4" in reqs[3]["messages"][-1]["content"]
    log = [json.loads(x) for x in (tmp_path / "usage.jsonl").read_text().splitlines()]
    assert [e["ok"] for e in log] == [False, False, False, True]
    # Haiku 5.5: $0.10 / $0.50 per MTok -> 1000 in + 200 out = $0.0002 per attempt
    assert log[0]["cost_usd"] == pytest.approx(0.0002)
    assert res.cost_usd == pytest.approx(0.0008)


def test_llm_gives_up_and_returns_last_parsed_value():
    from pydantic import BaseModel

    class Out(BaseModel):
        n: int

    llm = fake_llm('{"n": 1}', '{"n": 2}')
    with pytest.raises(LLMError) as exc:
        llm.ask("t", "s", "q", Out, check=lambda o: ["never ok"], max_attempts=2)
    assert exc.value.last_value.n == 2


def test_output_schema_is_closed_and_unconstrained():
    s = output_schema(team_news.TeamNewsOutput)
    rec = s["$defs"]["PlayerRecord"]
    assert rec["additionalProperties"] is False
    assert set(rec["required"]) == set(rec["properties"])
    assert "minimum" not in json.dumps(s) and "title" not in json.dumps(s)


def test_api_key_is_never_printed(monkeypatch):
    from oddsmaker.config import Settings

    s = Settings(anthropic_api_key="sk-ant-secret-123")
    assert "sk-ant-secret-123" not in repr(s) and "sk-ant-secret-123" not in str(s)
    assert s.anthropic_api_key.get_secret_value() == "sk-ant-secret-123"


def test_number_grounding():
    src = '{"book_price": "+120", "edge": "+4.0%", "kickoff": "Sat 22 Nov 15:00 UTC"}'
    assert ungrounded_numbers("Book +120, edge +4.0% on the 22nd", src) == []
    assert ungrounded_numbers("edge 4%, fair +115", src) == ["115"]  # 4 == 4.0, 115 is new
    assert ungrounded_numbers("1,250 fans", "1250") == []


# --- news holds (deterministic) --------------------------------------------------------------

def _inj(team, player, status, at, importance=None, source="team_news", conf=0.9):
    return Injury(match_id=1, team_id=team, player=player, status=status, importance=importance,
                  source_url=FPL_URL if source == "fpl" else PAGE_URL, confidence=conf,
                  applied=conf >= 0.7, taken_at=at, source=source)


def test_status_change_after_the_sharp_price_holds_the_bet(priced):
    with session_scope(priced) as s:
        # Known out before the sharp price: not news. Then a key player turns doubtful.
        s.add_all([_inj("arsenal", "Ben White", "out", NOW - timedelta(days=2), "key"),
                   _inj("arsenal", "Bukayo Saka", "doubtful", NOW + timedelta(minutes=20),
                        "key", conf=0.5)])  # low confidence still holds
    with session_scope(priced) as s:
        bets = news_hold.current_bets(s, NOW + timedelta(minutes=30))
        assert len(bets) == 1 and [e.player for e in bets[0].held_by] == ["Bukayo Saka"]
        out = news_hold.refresh_holds(s, NOW + timedelta(minutes=30))
        assert out == {"holds_stored": 1, "holds_released": 0, "held_bets": 1}
        assert news_hold.refresh_holds(s, NOW + timedelta(minutes=31))["holds_stored"] == 0
    # A newer Pinnacle price releases it.
    with session_scope(priced) as s:
        insert_odds_snapshots(s, [snap(1, "odds_api", "pinnacle", NOW + timedelta(minutes=50),
                                       2.10, 3.50, 3.70)])
    with session_scope(priced) as s:
        assert news_hold.release_holds(s, NOW + timedelta(hours=1)) == 1
        h = s.scalars(select(NewsHold)).one()
        assert (h.trigger, h.player, h.held_outcomes) == ("status_change", "Bukayo Saka", "H")
        assert h.sharp_taken_at == NOW - timedelta(hours=1)
        assert h.release_sharp_taken_at == NOW + timedelta(minutes=50)


def test_non_key_and_rotation_players_never_hold(priced):
    with session_scope(priced) as s:
        s.add_all([_inj("arsenal", "Ben White", "out", NOW + timedelta(minutes=5), "rotation"),
                   _inj("chelsea", "Some Fringe", "out", NOW + timedelta(minutes=5), "fringe")])
    with session_scope(priced) as s:
        assert news_hold.current_bets(s, NOW + timedelta(minutes=30))[0].held_by == ()


def test_fpl_status_change_of_a_key_player_counts(priced):
    with session_scope(priced) as s:
        s.add_all([_inj("arsenal", "Martin Ødegaard", "available", NOW - timedelta(days=3),
                        "key"),
                   _inj("arsenal", "Martin Odegaard", "doubtful", NOW + timedelta(minutes=10),
                        source="fpl", conf=1.0)])
    with session_scope(priced) as s:
        held = news_hold.current_bets(s, NOW + timedelta(minutes=30))[0].held_by
        assert [(e.trigger, e.player) for e in held] == [("status_change", "Martin Ødegaard")]


def test_lineup_omission_of_a_key_player(priced):
    xi = ["David Raya", "Ben White", "William Saliba", "Gabriel", "Riccardo Calafiori",
          "Declan Rice", "Mikel Merino", "Ethan Nwaneri", "Leandro Trossard", "Kai Havertz",
          "Gabriel Martinelli"]
    t_lineup = NOW + timedelta(minutes=15)
    with session_scope(priced) as s:
        s.add_all([_inj("arsenal", "Bukayo Saka", "available", NOW - timedelta(days=1), "key"),
                   _inj("arsenal", "Jurrien Timber", "out", NOW - timedelta(days=1), "key")])
        s.flush()
        insert_lineups(s, [dict(match_id=1, team_id="arsenal", player=p, player_ref=str(i),
                                position=None, starter=True, formation="4-3-3", source="espn",
                                taken_at=t_lineup) for i, p in enumerate(xi)])
    with session_scope(priced) as s:
        ev = news_hold.news_events(s, [1], NOW + timedelta(minutes=30))[1]
        # Saka is left out (news); Timber was already known out, so his omission is not news
        # (his own status event is a day old, before the sharp price, so it holds nothing).
        assert [(e.trigger, e.player, e.event_at) for e in ev] == [
            ("status_change", "Jurrien Timber", NOW - timedelta(days=1)),
            ("lineup_omission", "Bukayo Saka", t_lineup)]
        bet = news_hold.current_bets(s, NOW + timedelta(minutes=30))[0]
        assert [e.player for e in bet.held_by] == ["Bukayo Saka"]


def test_same_player_matching():
    assert news_hold.same_player("Bukayo Saka", "B. Saka")
    assert news_hold.same_player("Saka", "Bukayo Saka")
    assert news_hold.same_player("Martin Ødegaard", "Martin Odegaard")
    assert not news_hold.same_player("Gabriel Jesus", "Gabriel Martinelli")
    # FPL full names (seen in the first real run, 2026-11-28)
    assert news_hold.same_player("David Raya", "David Raya Martín")
    assert news_hold.same_player("Igor Thiago", "Igor Thiago Nascimento Rodrigues")
    assert not news_hold.same_player("Gabriel", "Gabriel Magalhães")  # mononym stays strict
    assert news_hold.same_player("Kaoru Mitoma", "Mitoma Kaoru")  # family name first in FPL
    assert not news_hold.same_player("Gabriel Jesus", "Gabriel Martinelli Silva")


def test_price_matches_flags_news_hold_only_for_bets():
    t_book = pd.Timestamp(NOW - timedelta(minutes=30))
    fair = (1 / 0.48, 1 / 0.27, 1 / 0.25)
    snaps = pd.DataFrame([{"match_id": 1, "source": "odds_api", "bookmaker": "pinnacle",
                           "taken_at": t_book, "home": fair[0], "draw": fair[1],
                           "away": fair[2], "spread_home": None, "spread_draw": None,
                           "spread_away": None}])
    sharp = pd.DataFrame([{"match_id": 1, "sharp_source": "odds_api:pinnacle",
                           "sharp_taken_at": t_book, "ps_h": .48, "ps_d": .27, "ps_a": .25}])
    prices = pd.DataFrame([{"match_id": 1, "price_h": 2.15, "price_d": 3.30, "price_a": None,
                            "book_h": "fanduel", "book_d": "betmgm", "book_a": None,
                            "taken_h": t_book, "taken_d": t_book, "taken_a": t_book,
                            "prices_taken_at": t_book}])
    ev = news_hold.NewsEvent(1, "arsenal", "Bukayo Saka", "status_change", NOW)
    r = pu.price_matches({1: (.3, .3, .4)}, sharp, prices, params(), snaps, events={1: [ev]})
    assert r.iloc[0]["flag_h"] == news_hold.NEWS_HOLD and r.iloc[0]["held_h"] == [ev]
    assert r.iloc[0]["flag_d"] == "no_bet" and r.iloc[0]["held_d"] == []
    old = news_hold.NewsEvent(1, "arsenal", "Bukayo Saka", "status_change",
                              NOW - timedelta(hours=2))  # before the sharp price: no hold
    r = pu.price_matches({1: (.3, .3, .4)}, sharp, prices, params(), snaps, events={1: [old]})
    assert r.iloc[0]["flag_h"] == "bet"


# --- team-news agent -------------------------------------------------------------------------

def test_team_news_end_to_end_with_holds(priced, tmp_path):
    with session_scope(priced) as s:
        s.add(_inj("chelsea", "Wesley Fofana", "out", NOW - timedelta(days=4), source="fpl",
                   conf=1.0))
    bad = (DATA / "team_news_reply_bad.json").read_text(encoding="utf-8")
    good = (DATA / "team_news_reply_good.json").read_text(encoding="utf-8")
    llm = fake_llm(bad, good, tmp_path=tmp_path)
    fetcher = FakeFetcher()
    t1 = NOW + timedelta(minutes=30)
    out = team_news.run(engine=priced, now=t1, llm=llm, fetcher=fetcher, sources=SOURCES,
                        state_dir=tmp_path / "state", leagues=["EPL"])
    # The index page was read and only the Arsenal-Chelsea preview followed.
    assert fetcher.urls == [INDEX_URL, PAGE_URL]
    prompt = llm.provider.requests[0]["messages"][0]["content"]
    # Only the team-news section reaches the LLM: no FPL data, no match preview, no "We say",
    # no photo credits.
    assert "Odegaard" in prompt and "possible starting lineup" in prompt
    for absent in ("FPL", "fantasy.premierleague", "scored twice last week", "We say",
                   "should control midfield", "Example Photo Agency"):
        assert absent not in prompt
    feedback = llm.provider.requests[1]["messages"][-1]["content"]
    assert "Gabriel Jesus: name not found" in feedback
    assert "team 'Manchester United' is not" in feedback
    # The good reply has one paraphrased quote (Fofana): not retried, kept unverified.
    assert len(llm.provider.requests) == 2
    assert out["llm_calls"] == 1 and out["new_records"] == 5
    assert out["quote_verified"] == 4 and out["quote_unverified"] == 1
    assert out["held_bets"] == 1 and "llm_minutes_per_match" in out
    with session_scope(priced) as s:
        rows = {r.player: r for r in s.scalars(select(Injury).where(
            Injury.source == "team_news"))}
        assert rows["Martin Odegaard"].expected_return == "around three weeks"
        assert rows["Martin Odegaard"].applied and rows["Martin Odegaard"].confidence == 1.0
        assert not rows["Wesley Fofana"].applied and rows["Wesley Fofana"].confidence == 0.0
        assert all(r.source_url == PAGE_URL for r in rows.values())
        holds = s.scalars(select(NewsHold).order_by(NewsHold.player)).all()
        # The Arsenal bet is held by key-player news on both sides (Odegaard out, Saka and
        # Palmer doubtful): the opponent's news makes the sharp price just as stale.
        assert {h.player for h in holds} == {"Bukayo Saka", "Martin Odegaard", "Cole Palmer"}
        assert all(h.injury_id is not None and h.held_outcomes == "H" for h in holds)
    # Quotes are checked, then discarded: not in the DB, not in the usage log.
    assert "picked up an ankle injury" not in (tmp_path / "usage.jsonl").read_text()
    # Same evidence again: no LLM call (would raise: no scripted reply left).
    again = team_news.run(engine=priced, now=t1 + timedelta(minutes=5), llm=llm,
                          fetcher=fetcher, sources=SOURCES, state_dir=tmp_path / "state",
                          leagues=["EPL"])
    assert again.get("llm_calls", 0) == 0 and again["evidence_unchanged"] == 1
    # The next pricing run drops the pick; a fresh Pinnacle price brings it back.
    out = pu.run(leagues=["EPL"], engine=priced, now=t1 + timedelta(minutes=10))
    assert out["outcomes_news_hold"] == 1 and out["new_picks"] == 0
    with session_scope(priced) as s:
        insert_odds_snapshots(s, [
            snap(1, "odds_api", "pinnacle", t1 + timedelta(minutes=20), 2.02, 3.62, 3.92),
            snap(1, "odds_api", "fanduel", t1 + timedelta(minutes=20), 2.20, 3.30, 3.50)])
    out = pu.run(leagues=["EPL"], engine=priced, now=t1 + timedelta(minutes=25))
    assert out["new_picks"] == 1 and out.get("outcomes_news_hold", 0) == 0
    assert out["holds_released"] == 3


def test_evidence_check():
    b = team_news.MatchBundle(Match(id=1, league="EPL", season="2627", kickoff_utc=KO,
                                    home_id="arsenal", away_id="chelsea"), "Arsenal", "Chelsea",
                              [team_news.Evidence(PAGE_URL, "page",
                                                  "Bukayo Saka is a doubt after being taken"
                                                  "\noff with a tight hamstring.")])
    rec = dict(player="Bukayo Saka", team="Arsenal", status="doubtful", importance="key",
               source_url=PAGE_URL)
    ok = team_news.quote_verified
    # line breaks / spacing / case / typographic quotes don't matter; words do
    assert ok(team_news.PlayerRecord(**rec, quote="Saka is a doubt after being taken off"), b)
    assert ok(team_news.PlayerRecord(**rec, quote="SAKA is a doubt"), b)
    assert not ok(team_news.PlayerRecord(**rec, quote="Saka is doubtful"), b)  # paraphrase
    assert not ok(team_news.PlayerRecord(**rec, quote="with a tight hamstring."), b)  # no name
    assert not ok(team_news.PlayerRecord(**{**rec, "source_url": INDEX_URL},
                                         quote="Saka is a doubt"), b)
    # Owner rule 2026-11-28: normalise (case, spaces, quote/dash styles, accents) and accept
    # near-exact copies (similarity >= 0.90).
    assert ok(team_news.PlayerRecord(**rec, quote="Saka is a doubt after bieng taken off"), b)
    assert ok(team_news.PlayerRecord(**rec, quote="Bukáyo Saka is a doubt"), b)
    assert team_news.quote_similarity("“Ødegaard” – out", '"Odegaard" - out') == 1.0
    # an over-long quote does not invalidate the reply; it is just unverified
    long_rec = team_news.PlayerRecord(**rec, quote="Bukayo Saka is a doubt " * 12)
    assert not ok(long_rec, b)


def test_section_is_the_team_news_block_only():
    page = (DATA / "news_page.txt").read_text(encoding="utf-8")
    sec = team_news.section(page, "^Team News$", "^We say")
    assert sec.startswith("Team News") and "Odegaard" in sec and "possible starting" in sec
    assert "We say" not in sec and "scored twice" not in sec and "©" not in sec
    assert team_news.section("Match preview only", "^Team News$", "^We say") is None


def test_team_news_without_evidence_makes_no_llm_call(engine, tmp_path):
    out = team_news.run(engine=engine, now=NOW, llm=fake_llm(), fetcher=FakeFetcher(),
                        sources=[], state_dir=tmp_path, leagues=["EPL"])
    assert out["matches"] == 1 and out["no_section"] == 1


def test_news_sources_must_be_approved(tmp_path):
    p = tmp_path / "ns.yaml"
    p.write_text("sources:\n  - {name: x, leagues: [EPL], url: 'https://a.example/'}\n")
    with pytest.raises(Exception, match="approved_on"):
        team_news.load_news_sources(p)
    p.write_text("sources:\n  - {name: x, leagues: [EPL], url: 'https://a.example/',"
                 " approved_on: soon}\n")
    with pytest.raises(Exception, match="approved_on"):
        team_news.load_news_sources(p)
    approved = {x.name: x for x in team_news.load_news_sources()}
    assert set(approved) == {"Sports Mole match previews", "ESPN injuries"}
    assert all(x.credit_name and x.credit_url for x in approved.values())


def test_trim_page_keeps_team_mentions():
    text = "\n".join(["filler"] * 5000 + ["Arsenal team news: Saka doubtful"] + ["x"] * 10)
    out = team_news.trim_page(text, ["Arsenal"], cap=2000)
    assert "Saka doubtful" in out and len(out) <= 2000


# --- data-QA agent ---------------------------------------------------------------------------

def _qa_results():
    return [
        Check("3. team names map to team_id", "FAIL", 3, "sources checked: ['espn']",
              [("espn", "EPL", "Man Utd FC, Nottm Forest, Wrexham")],
              {"unmapped": {("espn", "EPL"): ["Man Utd FC", "Nottm Forest", "Wrexham"]}}),
        Check("4a. odds within [1.01, 100], no NULLs", "FAIL", 1, "1 with NULL prices",
              [(9, 1, "kalshi", "kalshi", "pre_close", 2.0, None, 3.0)]),
        Check("5. duplicates", "PASS", 0),
    ]


def test_data_qa_applies_only_high_confidence_aliases(tmp_path):
    teams_path = tmp_path / "teams.yaml"
    shutil.copy(Path(__file__).parents[1] / "config" / "teams.yaml", teams_path)
    reply = (DATA / "data_qa_reply.json").read_text(encoding="utf-8")
    llm = fake_llm('{"aliases": [], "explanations": []}', reply, tmp_path=tmp_path)
    path = data_qa.run(_qa_results(), llm=llm, now=NOW, teams_path=teams_path,
                       qa_dir=tmp_path / "qa")
    # First reply was rejected for missing entries.
    assert "missing alias entries" in llm.provider.requests[1]["messages"][-1]["content"]
    teams = {t.id: t for t in load_team_config(teams_path)}
    assert "Nottm Forest" in teams["nottingham-forest"].aliases["espn"]  # 0.97: applied
    assert "Man Utd FC" not in teams["manchester-united"].aliases["espn"]  # 0.90: waits
    report = path.read_text(encoding="utf-8")
    assert "## Aliases auto-applied" in report and "Nottm Forest" in report
    assert "## Alias proposals waiting for you" in report and "Man Utd FC" in report
    assert "NULL draw price" in report
    logged = [json.loads(x) for x in
              (tmp_path / "qa" / "applied_aliases.jsonl").read_text().splitlines()]
    assert [(e["alias"], e["team_id"]) for e in logged] == [("Nottm Forest",
                                                             "nottingham-forest")]
    # Unchanged failures: no second LLM call (no scripted reply is left).
    assert data_qa.run(_qa_results(), llm=llm, now=NOW, teams_path=teams_path,
                       qa_dir=tmp_path / "qa") is None
    # Only the edited line changed.
    before = (Path(__file__).parents[1] / "config" / "teams.yaml").read_text(encoding="utf-8")
    diff = [(a, b) for a, b in zip(before.splitlines(), teams_path.read_text(
        encoding="utf-8").splitlines(), strict=True) if a != b]
    assert len(diff) == 1 and diff[0][1].startswith("  nottingham-forest: {name: Nottingham")


def test_data_qa_rejects_wrong_league_team():
    teams = load_team_config()
    _, payload = data_qa.build_prompt(_qa_results(), teams)
    out = data_qa.QAOutput.model_validate_json(
        (DATA / "data_qa_reply.json").read_text(encoding="utf-8"))
    out.aliases[0].team_id = "barcelona"
    assert any("not in EPL" in p for p in data_qa.check_output(out, payload, teams))


def test_data_qa_does_nothing_without_failures(tmp_path):
    assert data_qa.run([Check("5. duplicates", "PASS", 0)], llm=fake_llm(),
                       qa_dir=tmp_path) is None


def test_add_alias_extends_existing_source_to_a_list(tmp_path):
    p = tmp_path / "teams.yaml"
    shutil.copy(Path(__file__).parents[1] / "config" / "teams.yaml", p)
    data_qa.add_alias(p, "arsenal", "espn", "Arsenal FC")
    data_qa.add_alias(p, "nottingham-forest", "understat", "Nott'm: Forest")
    teams = {t.id: t for t in load_team_config(p)}
    assert teams["arsenal"].aliases["espn"] == ("Arsenal", "Arsenal FC")
    assert teams["nottingham-forest"].aliases["understat"] == ("Nott'm: Forest",)


# --- review agent ----------------------------------------------------------------------------

def _review_reply(fig_bets, summary, sentence_fmt):
    return json.dumps({"summary": summary, "pick_sentences": [
        {"pick_id": b["pick_id"], "sentence": sentence_fmt.format(**b)} for b in fig_bets]})


def test_review_rejects_ungrounded_numbers_and_writes_report(priced, tmp_path):
    with session_scope(priced) as s:
        fig = review.gather(s, NOW + timedelta(minutes=5))
    (b,) = fig.bets
    assert (b["book_price"], b["bookmaker"]) == ("+120", "fanduel")
    bad = _review_reply(fig.bets, "One match was priced and one value bet was made; "
                        "expect a 7% return.", "{bookmaker} has Arsenal at {book_price}.")
    good = _review_reply(
        fig.bets, "One match was priced and one value bet was made. None are settled yet, "
        "and no news holds were needed.",
        "{bookmaker} offers Arsenal at {book_price} against our fair price of {fair_price}, an "
        "edge of {edge}; the line has not moved since it opened at {book_first_price}.")
    llm = fake_llm(bad, good, tmp_path=tmp_path)
    path = review.run(engine=priced, now=NOW + timedelta(minutes=5), llm=llm,
                      out_dir=tmp_path / "weekly")
    feedback = llm.provider.requests[1]["messages"][-1]["content"]
    assert "numbers not in the input: 7" in feedback
    assert "must quote fair_price" in feedback
    text = path.read_text(encoding="utf-8")
    assert "edge of " + b["edge"] in text and "There were no value bets" not in text
    assert "1-800-GAMBLER" in text and path.name == "2026-11-20.md"
    with session_scope(priced) as s:  # the checked sentence is stored for the site
        (e,) = s.scalars(select(PickExplanation)).all()
    assert e.pick_id == b["pick_id"] and "edge of " + b["edge"] in e.sentence


def test_review_says_plainly_when_there_were_no_value_bets(engine, tmp_path):
    llm = fake_llm('{"summary": "A quiet week with nothing priced.", "pick_sentences": []}',
                   '{"summary": "There were no value bets this week. No matches were priced.",'
                   ' "pick_sentences": []}')
    path = review.run(engine=engine, now=NOW, llm=llm, out_dir=tmp_path)
    assert "There were no value bets" in llm.provider.requests[1]["messages"][-1]["content"]
    text = path.read_text(encoding="utf-8")
    assert "**There were no value bets this week.**" in text
    assert "None right now." in text


def test_review_report_survives_agent_failure(engine, tmp_path):
    llm = fake_llm("x", "x", "x")
    path = review.run(engine=engine, now=NOW, llm=llm, out_dir=tmp_path)
    assert "did not return a usable summary" in path.read_text(encoding="utf-8")


def test_held_bets_are_listed_separately_in_the_review(priced):
    with session_scope(priced) as s:
        s.add(_inj("arsenal", "Bukayo Saka", "out", NOW + timedelta(minutes=10), "key"))
    with session_scope(priced) as s:
        fig = review.gather(s, NOW + timedelta(minutes=20))
    assert fig.bets == [] and len(fig.held) == 1
    assert "key-player news (status_change)" in fig.held[0]["held_because"]
    # the weekly report is committed to the public repo: no player names from team news
    assert "Saka" not in str(fig.payload)


def test_pick_rows_are_not_mutated_by_agents(priced, tmp_path):
    """Agents never write predictions/picks; holds live in their own table."""
    with session_scope(priced) as s:
        before = [(p.id, p.price, p.ev) for p in s.scalars(select(Pick))]
        n_pred = len(s.scalars(select(Prediction)).all())
        s.add(_inj("arsenal", "Bukayo Saka", "out", NOW + timedelta(minutes=10), "key"))
    with session_scope(priced) as s:
        news_hold.refresh_holds(s, NOW + timedelta(minutes=20))
    with session_scope(priced) as s:
        assert [(p.id, p.price, p.ev) for p in s.scalars(select(Pick))] == before
        assert len(s.scalars(select(Prediction)).all()) == n_pred


def test_provider_failure_is_not_marked_as_extracted(priced, tmp_path):
    class Down(FakeProvider):
        def complete(self, *a, **k):
            raise ConnectionError("network down")

    out = team_news.run(engine=priced, now=NOW, llm=LLM(Down(), "claude-haiku-5-5", None),
                        fetcher=FakeFetcher(), sources=SOURCES, state_dir=tmp_path,
                        leagues=["EPL"])
    assert out["llm_failed"] == 1 and not list(tmp_path.glob("match-*.json"))


# --- approved sources (2026-11-27): ESPN injuries JSON, Sports Mole index, facts only --------

ESPN_SAMPLE = {"timestamp": "2026-11-27T10:00Z", "status": "success", "injuries": [
    {"id": "359", "displayName": "Arsenal", "injuries": [
        {"status": "Out", "shortComment": "Ankle injury.", "date": "2026-11-25T10:00Z",
         "athlete": {"displayName": "Martin Odegaard"},
         "details": {"type": "Ankle", "returnDate": "2026-12-14"}},
        {"status": "Day-To-Day", "athlete": {"displayName": "Bukayo Saka"}}]},
    {"id": "363", "displayName": "Everton", "injuries": [
        {"status": "Out", "athlete": {"displayName": "Someone Else"}}]}]}


class FakeEspnClient:
    def __init__(self, payload):
        self.payload, self.calls = payload, 0

    def get_json(self, path, max_age=None):
        self.calls += 1
        if isinstance(self.payload, Exception):
            raise self.payload
        return self.payload


ESPN_SRC = team_news.NewsSource(
    name="ESPN injuries", leagues=["EPL"], kind="espn_injuries", approved_on="2026-11-27",
    url="https://site.web.api.espn.com/apis/site/v2/sports/soccer/{espn}/injuries")


def _match():
    return Match(id=1, league="EPL", season="2627", kickoff_utc=KO, home_id="arsenal",
                 away_id="chelsea")


def test_espn_injuries_converted_by_code_for_the_two_teams():
    espn = team_news.EspnInjuries(FakeEspnClient(ESPN_SAMPLE))
    rows = team_news.espn_records(_match(), ["Arsenal"], ["Chelsea"], espn)
    assert rows == [
        {"team_id": "arsenal", "player": "Martin Odegaard", "status": "out", "reason": "Ankle",
         "expected_return": "2026-12-14"},
        {"team_id": "arsenal", "player": "Bukayo Saka", "status": "doubtful", "reason": None,
         "expected_return": None}]
    team_news.espn_records(_match(), ["Arsenal"], ["Chelsea"], espn)
    assert espn.client.calls == 1  # one call per league per run


@pytest.mark.parametrize("payload", [
    {"timestamp": "x", "status": "success", "season": {}, "injuries": []},  # seen live
    {"unexpected": True}, [], None, {"injuries": [{"displayName": "Arsenal",
                                                   "injuries": [{"status": "Out"}]}]},
    {"injuries": [{"displayName": "Arsenal", "injuries": [
        {"status": "Probable", "athlete": {"displayName": "X Y"}}]}]},  # unmapped status
    ConnectionError("down")])
def test_espn_injuries_empty_or_odd_payloads_give_no_rows(payload):
    from oddsmaker.ingest.api import ApiError

    if isinstance(payload, ConnectionError):
        payload = ApiError("espn_injuries /eng.1/injuries: ConnectionError")
    espn = team_news.EspnInjuries(FakeEspnClient(payload))
    assert team_news.espn_records(_match(), ["Arsenal"], ["Chelsea"], espn) == []


def test_espn_rows_stored_without_the_llm(engine, tmp_path):
    espn = team_news.EspnInjuries(FakeEspnClient(ESPN_SAMPLE))
    out = team_news.run(engine=engine, now=NOW, llm=fake_llm(), fetcher=FakeFetcher(),
                        sources=[ESPN_SRC], state_dir=tmp_path, leagues=["EPL"], espn=espn)
    assert out["espn_records"] == 2 and out.get("llm_calls", 0) == 0
    with session_scope(engine) as s:
        rows = s.scalars(select(Injury).where(Injury.source == "espn")).all()
        assert {(r.player, r.status, r.applied) for r in rows} == {
            ("Martin Odegaard", "out", True), ("Bukayo Saka", "doubtful", True)}
    again = team_news.run(engine=engine, now=NOW + timedelta(hours=1), llm=fake_llm(),
                          fetcher=FakeFetcher(), sources=[ESPN_SRC], state_dir=tmp_path,
                          leagues=["EPL"], espn=team_news.EspnInjuries(
                              FakeEspnClient(ESPN_SAMPLE)))
    assert again.get("espn_records", 0) == 0  # change-only


def test_team_news_runs_with_empty_espn_lists(engine, tmp_path):
    espn = team_news.EspnInjuries(FakeEspnClient({"injuries": []}))
    out = team_news.run(engine=engine, now=NOW, llm=fake_llm(), fetcher=FakeFetcher(),
                        sources=[ESPN_SRC], state_dir=tmp_path, leagues=["EPL"], espn=espn)
    assert out["no_section"] == 1 and out.get("espn_records", 0) == 0


def test_index_links_whole_word_and_preview_only():
    src = team_news.NewsSource(name="sm", leagues=["EPL"], url=INDEX_URL, kind="index",
                               max_links=1, link_must_contain="/preview/",
                               approved_on="2026-11-27")

    class Idx(FakeFetcher):
        def fetch(self, url):
            self.urls.append(url)
            if url == INDEX_URL:
                return PageText(url, "", [
                    {"text": "Arsenal v Chelsea live blog",
                     "href": "https://news.example.org/live/arsenal-chelsea"},
                    {"text": "Arsenal vs. Chelsea",
                     "href": "https://news.example.org/football/arsenal/preview/"
                             "arsenal-vs-chelsea-prediction-team-news-lineups_1.html"}], NOW)
            return PageText(url, "Arsenal team news: Saka doubtful", [], NOW)

    f = Idx()
    ev = team_news.page_evidence([src], _match(), ["Arsenal"], ["Chelsea"], f)
    assert len(ev) == 1 and "/preview/" in ev[0].url
    assert not team_news._mentions_team("winter break preview", ["Inter"])
    assert team_news._mentions_team("Inter vs. Milan", ["Inter"])


def test_reason_must_be_a_short_fact_not_article_text():
    import pydantic

    rec = dict(player="A B", team="Arsenal", status="out", importance="key",
               source_url=PAGE_URL, quote="A B is out")
    team_news.PlayerRecord(**rec, reason="hamstring injury")
    with pytest.raises(pydantic.ValidationError):
        team_news.PlayerRecord(**rec, reason="x" * (team_news.REASON_MAX + 1))


def test_page_text_cache_is_purged_after_two_days(tmp_path):
    import os
    import time

    from oddsmaker.ingest.pages import PlaywrightFetcher

    f = PlaywrightFetcher(cache_dir=tmp_path, robots=type("R", (), {"throttle": None})())
    old, new = tmp_path / "h" / "old.json", tmp_path / "h" / "new.json"
    old.parent.mkdir()
    old.write_text("{}"), new.write_text("{}")
    t = time.time() - 3 * 86400
    os.utime(old, (t, t))
    assert f.purge_text_older_than(timedelta(days=2)) == 1
    assert not old.exists() and new.exists()


class TwoPreviews(FakeFetcher):
    EVERTON = "https://news.example.org/football/everton-vs-fulham-team-news"

    def fetch(self, url):
        if url == self.EVERTON:
            self.urls.append(url)
            return PageText(url, "Team News\nFulham's Raul Jimenez is out with a knee injury."
                                 "\nWe say: 1-1", [], NOW)
        return super().fetch(url)


def test_finished_matches_are_committed_before_a_later_failure(engine, tmp_path):
    """A run stopped mid-way keeps earlier matches' records (commit per match)."""
    with session_scope(engine) as s:
        s.add(Team(id="everton", name="Everton", league="EPL"))
        s.add(Team(id="fulham", name="Fulham", league="EPL"))
        s.flush()
        s.add(Match(id=2, league="EPL", season="2627", kickoff_utc=KO + timedelta(hours=2),
                    home_id="everton", away_id="fulham", status="scheduled"))
    good = json.dumps({"records": [{
        "player": "Martin Odegaard", "team": "Arsenal", "status": "out", "reason": "ankle",
        "expected_return": None, "importance": "key", "source_url": PAGE_URL,
        "quote": "Arsenal will be without captain Martin Odegaard"}]})

    def boom(messages):
        raise KeyboardInterrupt  # the run is stopped during the second match

    with pytest.raises(KeyboardInterrupt):
        team_news.run(engine=engine, now=NOW, llm=fake_llm(good, boom), fetcher=TwoPreviews(),
                      sources=SOURCES, state_dir=tmp_path, leagues=["EPL"])
    with session_scope(engine) as s:
        assert [r.player for r in s.scalars(select(Injury).where(
            Injury.source == "team_news"))] == ["Martin Odegaard"]
    assert [f.name for f in tmp_path.glob("*match-*.json")] == ["team_news_match-1.json"]


# --- squad check (2026-11-28) ------------------------------------------------------------------

SQUADS = FakeSquads({
    "arsenal": ["Martin Ødegaard", "Bukayo Saka", "Ben White", "David Raya Martín"],
    "chelsea": ["Cole Palmer", "Wesley Fofana"]})


def _bundle(squads=SQUADS):
    b = team_news.MatchBundle(_match(), "Arsenal", "Chelsea", [team_news.Evidence(
        PAGE_URL, "page", (DATA / "news_page.txt").read_text(encoding="utf-8"))])
    b.squads = {t: squads.players("EPL", t) for t in ("arsenal", "chelsea")}
    return b


def _rec(player, team):
    return team_news.PlayerRecord(player=player, team=team, status="out", importance="key",
                                  source_url=PAGE_URL, quote=f"{player} is out")


def test_squad_check_catches_wrong_team_records():
    b = _bundle()
    assert team_news.record_problems(_rec("Martin Odegaard", "Arsenal"), b) == []
    assert team_news.record_problems(_rec("Cole Palmer", "Arsenal"), b) == [
        "Cole Palmer: plays for Chelsea, not Arsenal"]
    assert team_news.record_problems(_rec("Ben White", "Chelsea"), b) == [
        "Ben White: plays for Arsenal, not Chelsea"]
    # unknown squad: the check is skipped, never a reason to drop the record
    assert team_news.record_problems(_rec("Cole Palmer", "Arsenal"),
                                     _bundle(FakeSquads({}))) == []


def test_wrong_team_record_is_dropped_after_feedback(priced, tmp_path):
    wrong = json.dumps({"records": [
        {"player": "Cole Palmer", "team": "Arsenal", "status": "doubtful", "reason": "groin",
         "expected_return": None, "importance": "key", "source_url": PAGE_URL,
         "quote": "Chelsea are sweating on the fitness of Cole Palmer"},
        {"player": "Martin Odegaard", "team": "Arsenal", "status": "out", "reason": "ankle",
         "expected_return": None, "importance": "key", "source_url": PAGE_URL,
         "quote": "Arsenal will be without captain Martin Odegaard"}]})
    llm = fake_llm(wrong, wrong, wrong)
    out = team_news.run(engine=priced, now=NOW, llm=llm, fetcher=FakeFetcher(),
                        sources=SOURCES, state_dir=tmp_path, leagues=["EPL"], squads=SQUADS)
    feedback = llm.provider.requests[1]["messages"][-1]["content"]
    assert "Cole Palmer: plays for Chelsea, not Arsenal" in feedback
    assert out["partial_extractions"] == 1 and out["records_extracted"] == 1
    with session_scope(priced) as s:
        assert [r.player for r in s.scalars(select(Injury).where(
            Injury.source == "team_news"))] == ["Martin Odegaard"]


def test_squads_from_fpl_and_espn():
    import importlib

    import oddsmaker.ingest.squads as sqmod
    from oddsmaker.teams import TeamResolver

    Squads = importlib.reload(sqmod).Squads  # the real class (the autouse fixture stubs it)

    class Client:
        def __init__(self, payloads):
            self.payloads, self.paths = payloads, []

        def get_json(self, path, max_age=None):
            self.paths.append(path)
            return self.payloads[path]

    fpl = Client({"/bootstrap-static/": {"teams": [{"id": 1, "name": "Arsenal"}], "elements": [
        {"team": 1, "first_name": "Bukayo", "second_name": "Saka", "web_name": "Saka"}]}})
    espn = Client({
        "/esp.1/teams": {"sports": [{"leagues": [{"teams": [
            {"team": {"id": "83", "displayName": "Barcelona"}}]}]}]},
        "/esp.1/teams/83/roster": {"athletes": [{"displayName": "Pedri",
                                                 "fullName": "Pedro González López"}]}})
    res = TeamResolver({("fpl", "Arsenal"): "arsenal", ("espn", "Barcelona"): "barcelona"},
                       {"arsenal": "EPL", "barcelona": "LALIGA"})
    sq = Squads(fpl, espn, res)
    assert sq.players("EPL", "arsenal") == ["Bukayo Saka", "Saka"]
    assert sq.players("LALIGA", "barcelona") == ["Pedri", "Pedro González López"]
    assert sq.players("LALIGA", "real-madrid") is None  # unmapped: unchecked
    sq.players("LALIGA", "barcelona")
    assert espn.paths.count("/esp.1/teams/83/roster") == 1


# --- Groq provider (2026-11-28) ----------------------------------------------------------------

class FakeResp:
    def __init__(self, status=200, data=None, headers=None):
        self.status_code, self._data, self.headers = status, data or {}, headers or {}
        self.ok = status < 400
        self.text = json.dumps(self._data)

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, responses):
        self.responses, self.calls = list(responses), []

    def post(self, url, json=None, timeout=None, headers=None):
        self.calls.append({"url": url, "json": json, "headers": headers})
        return self.responses.pop(0)


def _ok(content='{"n": 1}', p=3000, c=2000):
    return FakeResp(200, {"choices": [{"message": {"content": content},
                                       "finish_reason": "stop"}],
                          "usage": {"prompt_tokens": p, "completion_tokens": c}})


class Clock:
    def __init__(self):
        self.t, self.sleeps = 1000.0, []

    def __call__(self):
        return self.t

    def sleep(self, s):
        self.sleeps.append(s)
        self.t += s


def test_groq_request_shape_and_key_handling(tmp_path):
    from oddsmaker.agents.llm import GroqProvider

    clock = Clock()
    sess = FakeSession([_ok()])
    g = GroqProvider("gsk-secret-123", tokens_used=lambda m: 0, sleep=clock.sleep,
                     clock=clock, session=sess)
    reply = g.complete("openai/gpt-oss-120b", "SYS", [{"role": "user", "content": "Q"}],
                       {"type": "object"}, 16000)
    body = sess.calls[0]["json"]
    assert body["messages"] == [{"role": "user", "content": "SYS" + chr(10) * 2 + "Q"}]
    assert body["response_format"]["json_schema"]["strict"] is True
    assert body["max_completion_tokens"] == 4096 and body["include_reasoning"] is False
    assert sess.calls[0]["headers"]["Authorization"] == "Bearer gsk-secret-123"
    assert "gsk-secret" not in repr(g)
    assert (reply.text, reply.input_tokens, reply.output_tokens) == ('{"n": 1}', 3000, 2000)


def test_groq_paces_tokens_per_minute_and_handles_429(tmp_path):
    from oddsmaker.agents.llm import GroqProvider

    clock = Clock()
    sess = FakeSession([_ok(), FakeResp(429, headers={"retry-after": "7"}), _ok()])
    g = GroqProvider("k", tpm=8000, tokens_used=lambda m: 0, sleep=clock.sleep,
                     clock=clock, session=sess)
    msg = [{"role": "user", "content": "x" * 3000}]
    g.complete("m", "s", msg, {}, 4096)  # 5,000 tokens used
    g.complete("m", "s", msg, {}, 4096)  # would exceed 8,000/min: waits; then a 429: waits
    assert clock.sleeps[0] >= 59 and 8.0 in clock.sleeps
    assert len(sess.calls) == 3


@pytest.mark.parametrize("retry_after", ["3600", "Wed, 21 Oct 2026 07:28:00 GMT"])
def test_groq_long_or_unreadable_retry_after_fails_fast(tmp_path, retry_after):
    from oddsmaker.agents.llm import GroqProvider

    clock = Clock()
    g = GroqProvider("k", tokens_used=lambda m: 0, sleep=clock.sleep, clock=clock,
                     session=FakeSession([FakeResp(429, headers={"retry-after": retry_after})]))
    with pytest.raises(RuntimeError, match="not waiting"):
        g.complete("m", "s", [{"role": "user", "content": "q"}], {}, 4096)
    assert clock.sleeps == []


def test_groq_refuses_beyond_the_daily_budget(tmp_path):
    from oddsmaker.agents.llm import GroqProvider

    used = {"openai/gpt-oss-120b": 199_000}
    g = GroqProvider("k", tpd=200_000, tokens_used=lambda m: used.get(m, 0),
                     session=FakeSession([_ok()]))
    with pytest.raises(RuntimeError, match="daily token budget"):
        g.complete("openai/gpt-oss-120b", "s", [{"role": "user", "content": "x" * 3000}], {},
                   4096)
    # each model has its own quota: the 20b model still has room
    g.complete("openai/gpt-oss-20b", "s", [{"role": "user", "content": "x" * 3000}], {}, 4096)


def test_groq_needs_a_usage_reader():
    from oddsmaker.agents.llm import GroqProvider

    with pytest.raises(ValueError, match="tokens_used"):
        GroqProvider("k")


def test_llm_switches_to_fallback_model_then_defers():
    from oddsmaker.agents.llm import GroqProvider

    used = {"big": 195_000, "small": 0}
    g = GroqProvider("k", tokens_used=lambda m: used[m], session=FakeSession([_ok()]))
    llm = LLM(g, "big", usage_log=None, fallback_model="small")
    assert llm.ensure_budget(10_000) and llm.model == "small"
    used["small"] = 195_000
    assert not llm.ensure_budget(10_000)  # both low: the caller defers


def test_llm_usage_goes_to_the_database(tmp_path):
    from oddsmaker.db.state import llm_tokens_since

    eng = get_engine(f"sqlite:///{(tmp_path / 'u.db').as_posix()}")
    create_all(eng)
    from pydantic import BaseModel

    class Out(BaseModel):
        n: int

    llm = LLM(FakeProvider('{"n": 1}'), "m", usage_log=None, usage_engine=eng)
    llm.ask("t", "s", "u", Out)
    since = datetime.now(UTC) - timedelta(hours=1)
    assert llm_tokens_since(eng, "anthropic", "m", since) == 1200