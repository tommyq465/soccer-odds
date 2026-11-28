"""Team-news agent: injury / availability records for matches in the next 36 hours.

Run: python -m oddsmaker.agents.team_news [--hours 36] [--leagues EPL ..] [--dry-run]

Scheduled once a day (Phase 6, .github/workflows/daily.yml), so each match is read a day or two
before kickoff; a preview whose section has not changed since it was read is not sent again.

Structured feeds are converted by code; the LLM reads only preview text (owner decision
2026-11-28):
- FPL (EPL) is converted in ingest/fpl_injuries.py (status, expected return and importance by
  rule). The LLM never sees FPL data.
- ESPN injuries JSON is converted here by code into rows with source='espn'.
- Sports Mole previews (config/news_sources.yaml) are fetched with Playwright (ingest/pages.py:
  robots.txt, >= 3 s spacing, cached, at most once a day) and trimmed to their team-news section
  (the "Team News" heading up to "We say:"). Only that section goes to the LLM.

For each match whose preview section changed since the last successful extraction (hash in the
job_state table, so a fresh GitHub runner remembers it), the LLM returns one record per
player: player, team, status (out/doubtful/available), reason, expected return, importance
(key/rotation/fringe), source URL and a short quote copied from the section. Code then:
1. rejects records whose team is not one of the two teams, whose source URL was not given, whose
   player is not named in the section, or whose player is not in that team's current squad
   (ingest/squads.py: FPL for the EPL, ESPN rosters for the other leagues; skipped when a squad
   is unknown; a player missing from the cached squad triggers one refetch of that squad
   before the record is dropped). These go back as feedback; after the last attempt only
   valid records are kept;
2. runs the evidence check instead of trusting a self-reported confidence: applied (may be shown
   as fact) only if the quote names the player and matches the section text at >= 90%
   similarity after normalisation (case, whitespace, quote/dash styles, accents). A failed
   quote is not retried; the record is kept unverified. confidence is
   stored as 1.0 (quote verified) or 0.0 (not verified). The quote itself is never stored or
   logged (owner condition: facts and URL only, never article text);
3. stores changes only (status, importance or verification differ from the player's last
   team-news record) in `injuries` with source='team_news', committing after each match;
4. refreshes news holds (pricing/news_hold.py).

Token budget (Groq free plan): before each match the LLM wrapper checks the model's tokens left
today (llm_usage table, last 24 h); when the primary model is low it switches to the fallback
model (GROQ_FALLBACK_MODEL, its own quota); when both are low the remaining matches are
deferred to the next run (nearest kickoffs are read first). A reserve is kept for the review
and data-QA agents.

Never used for backtests: LLM output exists only for live matches.
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import logging
import re
import unicodedata
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from oddsmaker.agents.llm import LLM, LLMError, get_llm
from oddsmaker.config import CACHE_DIR, LEAGUES, REPO_ROOT
from oddsmaker.db.models import Injury, Lineup, Match, Team
from oddsmaker.ingest.common import PRICEABLE_STATUS
from oddsmaker.pricing.news_hold import (
    TEAM_NEWS_SOURCE,
    normalize_name,
    refresh_holds,
    same_player,
)

log = logging.getLogger(__name__)

AGENT = "team_news"
ESPN_SOURCE = "espn"
NEWS_SOURCES_YAML = REPO_ROOT / "config" / "news_sources.yaml"
STATE_DIR = CACHE_DIR / "team_news"  # file state for local runs; production uses job_state
STATE_PREFIX = "team_news:"
# Tokens a match may need: prompt (~chars/3) plus room for the reply and a retry; and a reserve
# left for the other agents (review, data-QA) on the same daily quota.
REPLY_TOKENS_ESTIMATE = 4000
AGENT_RESERVE_TOKENS = 15_000
MAX_PAGE_CHARS = 40_000  # per page sent to the LLM; longer pages are cut to team mentions
REASON_MAX = 80  # chars; a short fact such as "hamstring injury", never a quoted passage
RETURN_MAX = 40  # chars; e.g. "early December"
QUOTE_MAX = 200  # chars; the evidence quote (checked, then discarded)


# --- config ----------------------------------------------------------------------------------

class NewsSource(BaseModel):
    name: str
    leagues: list[str]
    url: str  # for kind espn_injuries: a template with {espn} (the league's ESPN slug)
    kind: Literal["page", "index", "espn_injuries"] = "page"
    max_links: int = Field(2, ge=1, le=5)
    link_must_contain: str | None = None  # index only: followed links must contain this
    # Pages: only the lines from a line matching section_start up to (not including) a line
    # matching section_end are sent to the LLM (regexes, case-insensitive). A page without the
    # start heading is skipped rather than sent whole.
    section_start: str | None = None
    section_end: str | None = None
    approved_on: date  # required: only owner-approved sources are ever fetched
    credit_name: str = ""  # shown with a link on the site wherever its facts appear
    credit_url: str = ""
    terms_note: str = ""


def load_news_sources(path: Path = NEWS_SOURCES_YAML) -> list[NewsSource]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    out = [NewsSource(**s) for s in raw.get("sources") or []]
    for s in out:
        bad = set(s.leagues) - set(LEAGUES)
        if bad:
            raise ValueError(f"news_sources.yaml: {s.name}: unknown leagues {sorted(bad)}")
    return out


# --- LLM schema ------------------------------------------------------------------------------

class PlayerRecord(BaseModel):
    player: str
    team: str
    status: Literal["out", "doubtful", "available"]
    # Short facts only (owner condition 2026-11-27: never store article text): length-capped.
    reason: str | None = Field(None, max_length=REASON_MAX)
    expected_return: str | None = Field(None, max_length=RETURN_MAX)
    importance: Literal["key", "rotation", "fringe"]
    source_url: str
    # Evidence for the evidence check; verified against the section text, never stored. No
    # length limit here: an over-long quote just fails the check (unverified), it does not
    # invalidate the reply.
    quote: str = ""


class TeamNewsOutput(BaseModel):
    records: list[PlayerRecord]


SYSTEM = """You extract football (soccer) team news into structured records.

You receive one upcoming match, its two teams, and the team-news section of a match preview
(with its source_url). A confirmed lineup may follow as context; it must not be cited.

Return one record per player the section says is injured, ill, suspended, doubtful, a fitness
concern, or back available after an absence. Cover BOTH teams: go through the home team's news,
then the away team's. For each record:
- player: the name as written in the section.
- team: exactly one of the two team names given.
- status: "out" if the section says he will miss the match (injured, suspended, ruled out,
  not expected back until after the match); "doubtful" if it says he is a doubt, faces a
  fitness test or may miss it; "available" if it says he is fit or back.
- reason: the reason in a few words (e.g. "hamstring injury", "suspension"), at most 80
  characters, in your own words. Or null.
- expected_return: in a few words as stated (e.g. "early December"), at most 40 characters, or
  null. Never invent one.
- importance: "key" (a regular starter, e.g. in the possible starting lineup), "rotation"
  (plays often but not always) or "fringe" (rarely plays).
- source_url: copied exactly from the section header.
- quote: a short quote (one clause, at most 200 characters) copied word for word from the
  section, that names the player and states his status. Do not paraphrase.

Rules: only players of these two teams; only what the section states; no player twice; no
records for players who are only listed in a lineup. Return {"records": []} when the section
reports no absences."""


# --- evidence --------------------------------------------------------------------------------

@dataclass
class Evidence:
    url: str
    kind: str  # page
    text: str


@dataclass
class MatchBundle:
    match: Match
    home_name: str
    away_name: str
    citable: list[Evidence] = field(default_factory=list)
    lineup_context: str = ""
    espn_rows: list[dict] = field(default_factory=list)  # converted by code, never to the LLM
    # team_id -> current squad names (ingest/squads.py), or None when unknown (check skipped)
    squads: dict[str, list[str] | None] = field(default_factory=dict)
    refresh: object = None  # team_id -> refetched squad (Squads.refresh), or None
    refreshed: set = field(default_factory=set)

    def refreshed_squad(self, team_id: str) -> list[str] | None:
        """Refetch a team's squad once (a cached squad can miss a new signing)."""
        if team_id not in self.refreshed and callable(self.refresh):
            self.refreshed.add(team_id)
            new = self.refresh(team_id)
            if new:
                self.squads[team_id] = new
        return self.squads.get(team_id)

    def team_ids(self) -> dict[str, str]:
        """Normalised team name or id -> team id."""
        m = self.match
        return {normalize_name(self.home_name): m.home_id, normalize_name(m.home_id): m.home_id,
                normalize_name(self.away_name): m.away_id, normalize_name(m.away_id): m.away_id}

    def prompt(self) -> str:
        m = self.match
        parts = [f"Match: {self.home_name} (home) v {self.away_name} (away), league {m.league}, "
                 f"kickoff {m.kickoff_utc:%Y-%m-%d %H:%M} UTC.",
                 f"Team names to use: \"{self.home_name}\" or \"{self.away_name}\".", "",
                 "TEAM-NEWS SECTION:"]
        for e in self.citable:
            parts += [f"--- source_url: {e.url}", e.text, ""]
        if self.lineup_context:
            parts += ["CONTEXT, NOT CITABLE (confirmed lineups):", self.lineup_context]
        return "\n".join(parts)

    def digest(self) -> str:
        return hashlib.sha256(self.prompt().encode()).hexdigest()[:20]


def candidate_matches(session: Session, now: datetime, hours: float,
                      leagues: list[str]) -> list[Match]:
    q = select(Match).where(Match.league.in_(leagues), Match.status == PRICEABLE_STATUS,
                            Match.kickoff_utc > now,
                            Match.kickoff_utc <= now + timedelta(hours=hours))
    return list(session.scalars(q.order_by(Match.kickoff_utc)))


def lineup_context(session: Session, match: Match, names: dict[str, str]) -> str:
    out = []
    for team in (match.home_id, match.away_id):
        last = session.execute(select(Lineup.taken_at).where(
            Lineup.match_id == match.id, Lineup.team_id == team)
            .order_by(Lineup.taken_at.desc()).limit(1)).scalar()
        if last is None:
            continue
        rows = session.execute(select(Lineup.player, Lineup.starter).where(
            Lineup.match_id == match.id, Lineup.team_id == team, Lineup.taken_at == last)).all()
        xi = ", ".join(p for p, s in rows if s)
        bench = ", ".join(p for p, s in rows if not s)
        out.append(f"{names[team]} starting XI ({last:%H:%M} UTC): {xi}. Bench: {bench}.")
    return "\n".join(out)


def section(text: str, start: str | None, end: str | None) -> str | None:
    """The lines from the first line matching ``start`` up to a line matching ``end``.

    Photo-credit lines ("© ...") are dropped. Returns None when ``start`` is set but not found,
    so a page without a team-news heading is never sent whole.
    """
    lines = text.splitlines()
    if start:
        i = next((k for k, ln in enumerate(lines) if re.search(start, ln.strip(), re.I)), None)
        if i is None:
            return None
        lines = lines[i:]
    if end:
        j = next((k for k, ln in enumerate(lines) if k > 0 and re.search(end, ln.strip(), re.I)),
                 None)
        if j is not None:
            lines = lines[:j]
    keep = [ln for ln in lines if ln.strip() and not ln.strip().startswith("©")]
    return "\n".join(keep)


def trim_page(text: str, team_names: list[str], cap: int = MAX_PAGE_CHARS) -> str:
    """Pages over ``cap`` chars keep only lines near a mention of either team (logged)."""
    if len(text) <= cap:
        return text
    lines = text.splitlines()
    keys = [normalize_name(n) for n in team_names if n]
    keep = set()
    for i, line in enumerate(lines):
        if any(k and k in normalize_name(line) for k in keys):
            keep.update(range(max(0, i - 3), min(len(lines), i + 25)))
    out = "\n".join(lines[i] for i in sorted(keep))
    if len(out) > cap:
        log.warning("page still %d chars after trimming to team mentions; cut to %d",
                    len(out), cap)
        out = out[:cap]
    log.info("page trimmed from %d to %d chars (lines near %s)", len(text), len(out), team_names)
    return out


def _mentions_team(blob: str, team_names: list[str]) -> bool:
    """Whole-word match of any team name/alias ('Inter' does not match 'winter')."""
    blob = f" {normalize_name(blob)} "
    return any(f" {normalize_name(n)} " in blob for n in team_names if normalize_name(n))


# --- ESPN injuries JSON (owner-approved 2026-11-27), converted by code -----------------------
# The endpoint returned "injuries": [] for every league when it was approved, so the entry
# layout below follows ESPN's injuries feeds for other sports and is parsed defensively: an
# empty list, a missing key or an unexpected shape gives no rows, never an error.

ESPN_OUT = ("out", "injured reserve", "suspension", "suspended")
ESPN_DOUBTFUL = ("day-to-day", "questionable", "doubtful")


class EspnInjuries:
    """Fetches each league's injuries JSON at most once per run (and per 6 h via the cache)."""

    BASE = "https://site.web.api.espn.com/apis/site/v2/sports/soccer"

    def __init__(self, client=None):
        if client is None:
            from oddsmaker.ingest.api import ApiClient

            client = ApiClient(self.BASE, "espn_injuries")
        self.client = client
        self._data: dict[str, dict | None] = {}

    def league(self, slug: str) -> dict | None:
        if slug not in self._data:
            from oddsmaker.ingest.api import ApiError

            try:
                self._data[slug] = self.client.get_json(f"/{slug}/injuries",
                                                        max_age=timedelta(hours=6))
            except (ApiError, ValueError) as exc:
                log.warning("ESPN injuries %s unavailable: %s", slug, exc)
                self._data[slug] = None
        return self._data[slug]


def parse_espn_injuries(data) -> list[dict]:
    """[{team, player, status, type, return_date}] from an ESPN injuries payload."""
    out = []
    blocks = data.get("injuries") if isinstance(data, dict) else None
    if not isinstance(blocks, list):
        if data is not None:
            log.warning("ESPN injuries: unexpected payload (no 'injuries' list); skipped")
        return out
    for block in blocks:
        if not isinstance(block, dict):
            continue
        team = block.get("displayName") or (block.get("team") or {}).get("displayName")
        for e in block.get("injuries") or []:
            if not isinstance(e, dict):
                continue
            athlete = e.get("athlete") or {}
            player = athlete.get("displayName") if isinstance(athlete, dict) else None
            team_e = team or ((athlete.get("team") or {}).get("displayName")
                              if isinstance(athlete, dict) else None)
            if not player or not team_e:
                continue
            details = e.get("details") if isinstance(e.get("details"), dict) else {}
            out.append({"team": team_e, "player": player, "status": e.get("status") or "",
                        "type": details.get("type") or "",
                        "return_date": details.get("returnDate") or ""})
    return out


def espn_status(raw: str) -> str | None:
    s = (raw or "").strip().lower()
    if s in ESPN_OUT:
        return "out"
    if s in ESPN_DOUBTFUL:
        return "doubtful"
    if s:
        log.info("ESPN injury status %r not mapped; skipped", raw)
    return None


def espn_records(match: Match, home: list[str], away: list[str], espn: EspnInjuries
                 ) -> list[dict]:
    """ESPN injuries for the two teams, mapped by code: [{team_id, player, status, ...}]."""
    rows = parse_espn_injuries(espn.league(LEAGUES[match.league].espn))
    sides = {normalize_name(n): match.home_id for n in home}
    sides.update({normalize_name(n): match.away_id for n in away})
    out = []
    for r in rows:
        team_id, status = sides.get(normalize_name(r["team"])), espn_status(r["status"])
        if team_id is None or status is None:
            continue
        out.append({"team_id": team_id, "player": r["player"], "status": status,
                    "reason": (r["type"] or None) and r["type"][:REASON_MAX],
                    "expected_return": (r["return_date"] or None)
                    and r["return_date"][:RETURN_MAX]})
    return out


def page_evidence(sources: list[NewsSource], match: Match, home: list[str], away: list[str],
                  fetcher) -> list[Evidence]:
    out = []
    for src in sources:
        if match.league not in src.leagues or src.kind == "espn_injuries" or fetcher is None:
            continue
        page = fetcher.fetch(src.url)
        if page is None:
            continue
        urls = [src.url] if src.kind == "page" else _follow(src, page, home, away)
        for url in urls:
            sub = page if url == src.url else fetcher.fetch(url)
            if sub is None:
                continue
            text = section(sub.text, src.section_start, src.section_end)
            if text is None:
                log.warning("%s: no team-news section found; page skipped", url)
                continue
            out.append(Evidence(sub.url, "page", trim_page(text, home + away)))
    return out


def _follow(src: NewsSource, page, home: list[str], away: list[str]) -> list[str]:
    followed = []
    host = urlsplit(src.url).netloc
    for link in page.links:
        href = link.get("href", "")
        blob = f"{link.get('text', '')} {href.replace('-', ' ')}"
        if not href or urlsplit(href).netloc != host:  # never leave the approved site
            continue
        if src.link_must_contain and src.link_must_contain not in href:
            continue
        if href not in followed and _mentions_team(blob, home) and _mentions_team(blob, away):
            followed.append(href)
        if len(followed) >= src.max_links:
            break
    return followed


def team_aliases(session: Session, team_id: str) -> list[str]:
    from oddsmaker.db.models import TeamAlias

    names = {a for a in session.scalars(select(TeamAlias.alias).where(
        TeamAlias.team_id == team_id))}
    t = session.get(Team, team_id)
    if t is not None:
        names.add(t.name)
    return sorted(names)


def gather(session: Session, now: datetime, hours: float, leagues: list[str],
           sources: list[NewsSource], fetcher, espn: EspnInjuries | None = None,
           squads=None) -> list[MatchBundle]:
    bundles = []
    for m in candidate_matches(session, now, hours, leagues):
        names = {}
        for tid in (m.home_id, m.away_id):
            t = session.get(Team, tid)
            names[tid] = t.name if t is not None else tid
        b = MatchBundle(m, names[m.home_id], names[m.away_id])
        home, away = team_aliases(session, m.home_id), team_aliases(session, m.away_id)
        b.citable = page_evidence(sources, m, home, away, fetcher)
        if espn is not None and any(s.kind == "espn_injuries" and m.league in s.leagues
                                    for s in sources):
            b.espn_rows = espn_records(m, home, away, espn)
        b.lineup_context = lineup_context(session, m, names)
        if squads is not None and b.citable:
            b.squads = {t: squads.players(m.league, t) for t in (m.home_id, m.away_id)}
            if hasattr(squads, "refresh"):
                b.refresh = lambda t, lg=m.league: squads.refresh(lg, t)
        bundles.append(b)
    return bundles


# --- validation, evidence check and storage ---------------------------------------------------

_QUOTE_CHARS = str.maketrans({"\u2018": "'", "\u2019": "'", "\u201a": "'", "\u2032": "'",
                              "\u201c": '"', "\u201d": '"', "\u201e": '"', "\u2033": '"',
                              "\u2010": "-", "\u2011": "-", "\u2012": "-", "\u2013": "-",
                              "\u2014": "-", "\u2015": "-", "\u2212": "-", "\u00a0": " ",
                              "\u00f8": "o", "\u00d8": "o", "\u0131": "i", "\u00df": "ss"})
QUOTE_MIN_SIMILARITY = 0.90  # owner rule 2026-11-28: near-exact copies count as copied


def _flat(text: str) -> str:
    """Normalised for the quote check: typographic quotes/dashes unified, accents removed,
    lower-cased, whitespace collapsed."""
    t = unicodedata.normalize("NFKD", (text or "").translate(_QUOTE_CHARS))
    t = "".join(c for c in t if not unicodedata.combining(c))
    return " ".join(t.split()).casefold()


def quote_similarity(quote: str, text: str) -> float:
    """Best similarity (0-1, difflib ratio) between ``quote`` and any same-length stretch of
    ``text`` starting at a word boundary; both normalised with ``_flat``. 1.0 = exact copy."""
    q, t = _flat(quote), _flat(text)
    if not q or not t:
        return 0.0
    if q in t:
        return 1.0
    n, best = len(q), 0.0
    starts = [0] + [i + 1 for i, c in enumerate(t) if c == " "]
    sm = difflib.SequenceMatcher(autojunk=False)
    sm.set_seq2(q)
    for i in starts:
        for m in (n - n // 10, n, n + n // 10):  # allow a few dropped / added characters
            sm.set_seq1(t[i:i + m])
            if sm.real_quick_ratio() <= best or sm.quick_ratio() <= best:
                continue
            best = max(best, sm.ratio())
    return best


def names_player(text: str, player: str) -> bool:
    """The player's full name, or his last name as a whole word, appears in ``text``."""
    t, p = f" {normalize_name(text)} ", normalize_name(player)
    return bool(p) and (f" {p} " in t or f" {p.split()[-1]} " in t)


def quote_verified(rec: PlayerRecord, bundle: MatchBundle) -> bool:
    """Evidence check: the quote names the player, is at most QUOTE_MAX characters, and matches
    a stretch of the cited section with similarity >= QUOTE_MIN_SIMILARITY after
    normalisation (case, whitespace, quote/dash styles, accents)."""
    src = next((e for e in bundle.citable if e.url == rec.source_url), None)
    quote = rec.quote or ""
    return (src is not None and 8 <= len(_flat(quote)) <= QUOTE_MAX
            and names_player(quote, rec.player)
            and quote_similarity(quote, src.text) >= QUOTE_MIN_SIMILARITY)


def record_problems(rec: PlayerRecord, bundle: MatchBundle) -> list[str]:
    """Hard problems: the record is dropped if they remain after the last attempt."""
    problems = []
    if normalize_name(rec.team) not in bundle.team_ids():
        problems.append(f"{rec.player}: team {rec.team!r} is not "
                        f"{bundle.home_name!r} or {bundle.away_name!r}")
    src = next((e for e in bundle.citable if e.url == rec.source_url), None)
    if src is None:
        problems.append(f"{rec.player}: source_url {rec.source_url!r} is not the section's "
                        "source_url")
    elif not names_player(src.text, rec.player):
        problems.append(f"{rec.player}: name not found in the section")
    if normalize_name(rec.team) in bundle.team_ids():
        problems += squad_problems(rec, bundle)
    return problems


def in_squad(player: str, squad: list[str]) -> bool:
    return any(same_player(player, n) for n in squad)


def squad_problems(rec: PlayerRecord, bundle: MatchBundle) -> list[str]:
    """Squad check (owner decision 2026-11-28): the player must be in the squad of the team the
    record names (FPL for the EPL, ESPN rosters elsewhere). Skipped when the squad is unknown."""
    ids = bundle.team_ids()
    team_id = ids[normalize_name(rec.team)]
    squad = bundle.squads.get(team_id)
    if squad is None or in_squad(rec.player, squad):
        return []
    squad = bundle.refreshed_squad(team_id)  # not there: refetch once before dropping
    if squad is None or in_squad(rec.player, squad):
        return []
    m = bundle.match
    other_id = m.away_id if team_id == m.home_id else m.home_id
    other_name = bundle.away_name if team_id == m.home_id else bundle.home_name
    other = bundle.squads.get(other_id)
    if other is not None and in_squad(rec.player, other):
        return [f"{rec.player}: plays for {other_name}, not {rec.team}"]
    return [f"{rec.player}: not in {rec.team}'s current squad"]


def check_output(out: TeamNewsOutput, bundle: MatchBundle) -> list[str]:
    """Feedback for a retry: hard problems only. A failed quote is not retried (retries did not
    fix copying in the first runs and cost minutes per match); the record is kept unverified."""
    problems, seen = [], set()
    for rec in out.records:
        problems += record_problems(rec, bundle)
        key = (normalize_name(rec.team), normalize_name(rec.player))
        if key in seen:
            problems.append(f"{rec.player}: listed twice")
        seen.add(key)
    return problems


def valid_records(out: TeamNewsOutput | None, bundle: MatchBundle) -> list[PlayerRecord]:
    """Records without hard problems (an unverified quote is kept, with applied = False)."""
    if out is None:
        return []
    keep, seen = [], set()
    for rec in out.records:
        key = (normalize_name(rec.team), normalize_name(rec.player))
        if record_problems(rec, bundle) or key in seen:
            continue
        seen.add(key)
        keep.append(rec)
    return keep


def _latest(session: Session, team_ids: tuple[str, str], source: str
            ) -> dict[tuple[str, str], Injury]:
    q = (select(Injury).where(Injury.team_id.in_(team_ids), Injury.source == source)
         .order_by(Injury.taken_at, Injury.id))
    return {(r.team_id, normalize_name(r.player)): r for r in session.scalars(q)}


def store_records(session: Session, bundle: MatchBundle, records: list[PlayerRecord],
                  now: datetime, dry_run: bool = False) -> Counter:
    stats = Counter()
    m = bundle.match
    latest = _latest(session, (m.home_id, m.away_id), TEAM_NEWS_SOURCE)
    ids = bundle.team_ids()
    for rec in records:
        team_id = ids[normalize_name(rec.team)]
        verified = quote_verified(rec, bundle)
        stats["quote_verified" if verified else "quote_unverified"] += 1
        prev = latest.get((team_id, normalize_name(rec.player)))
        if prev and (prev.status, prev.importance, prev.applied) == (
                rec.status, rec.importance, verified):
            stats["unchanged"] += 1
            continue
        stats["new_records"] += 1
        if not dry_run:
            session.add(Injury(
                match_id=m.id, team_id=team_id, player=rec.player, status=rec.status,
                reason=rec.reason, importance=rec.importance, source_url=rec.source_url,
                confidence=1.0 if verified else 0.0, applied=verified, taken_at=now,
                expected_return=rec.expected_return, source=TEAM_NEWS_SOURCE))
    session.flush()
    return stats


def store_espn(session: Session, bundle: MatchBundle, url: str, now: datetime,
               dry_run: bool = False) -> Counter:
    """ESPN rows by code: written when the player's status differs from his last ESPN row."""
    stats = Counter()
    m = bundle.match
    latest = _latest(session, (m.home_id, m.away_id), ESPN_SOURCE)
    for r in bundle.espn_rows:
        prev = latest.get((r["team_id"], normalize_name(r["player"])))
        if prev and prev.status == r["status"]:
            continue
        stats["espn_records"] += 1
        if not dry_run:
            session.add(Injury(
                match_id=m.id, team_id=r["team_id"], player=r["player"], status=r["status"],
                reason=r["reason"], importance=None, source_url=url, confidence=1.0,
                applied=True, taken_at=now, expected_return=r["expected_return"],
                source=ESPN_SOURCE))
    session.flush()
    return stats


def _state_key(match_id: int) -> str:
    return f"{STATE_PREFIX}match-{match_id}"


def already_extracted(bundle: MatchBundle, state) -> bool:
    last = state.get(_state_key(bundle.match.id)) or {}
    return last.get("digest") == bundle.digest()


def mark_extracted(bundle: MatchBundle, state, now: datetime) -> None:
    state.set(_state_key(bundle.match.id), {"digest": bundle.digest(), "at": now.isoformat()},
              now)


# --- job -------------------------------------------------------------------------------------

def run(hours: float = 36, leagues: list[str] | None = None, dry_run: bool = False, engine=None,
        now: datetime | None = None, llm: LLM | None = None, fetcher=None,
        sources: list[NewsSource] | None = None, state_dir: Path | None = None,
        espn: EspnInjuries | None = None, squads=None, state=None) -> dict:
    import time

    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine, session_scope
    from oddsmaker.ingest.odds_api import load_bookmakers

    leagues = leagues or list(LEAGUES)
    now = now or datetime.now(UTC)
    sources = load_news_sources() if sources is None else sources
    engine = engine or get_engine()
    create_all(engine)
    if state is None:  # job_state in the database, or files when a folder is given (tests)
        from oddsmaker.db.state import DbState, FileState

        state = FileState(state_dir) if state_dir is not None else DbState(engine)
    stats = Counter(sources=len(sources))
    espn_src = next((x for x in sources if x.kind == "espn_injuries"), None)
    own_fetcher = fetcher is None and any(x.kind in ("page", "index") for x in sources)
    if espn is None and espn_src is not None:
        espn = EspnInjuries()
    if squads is None:
        from oddsmaker.ingest.squads import Squads

        squads = Squads()
    if own_fetcher:
        from oddsmaker.ingest.pages import PlaywrightFetcher

        # A dry run does not record fetch dates, so it never uses up the day's page load.
        fetcher = PlaywrightFetcher(state=None if dry_run else state).__enter__()
    llm_seconds: list[float] = []
    try:
        with session_scope(engine) as s:
            if own_fetcher:
                fetcher.purge_text_older_than(timedelta(days=2))
            bundles = gather(s, now, hours, leagues, sources, fetcher, espn, squads)
            stats["teams_squad_unchecked"] = sum(
                v is None for b in bundles for v in b.squads.values())
            stats["matches"] = len(bundles)
            stats["matches_with_section"] = sum(bool(b.citable) for b in bundles)
            consecutive_failures = 0
            for b in bundles:
                label = f"{b.home_name} v {b.away_name}"
                if b.espn_rows and espn_src is not None:
                    url = espn_src.url.format(espn=LEAGUES[b.match.league].espn)
                    stats.update(store_espn(s, b, url, now, dry_run))
                if not b.citable:
                    stats["no_section"] += 1
                    if not dry_run:
                        s.commit()
                    continue
                if already_extracted(b, state):
                    stats["evidence_unchanged"] += 1
                    continue
                if dry_run:  # a dry run never spends LLM tokens
                    stats["would_call_llm"] += 1
                    continue
                llm = llm or get_llm(engine=engine)
                need = len(b.prompt()) // 3 + REPLY_TOKENS_ESTIMATE + AGENT_RESERVE_TOKENS
                if not llm.ensure_budget(need):
                    left = len(bundles) - bundles.index(b)
                    stats["deferred_token_budget"] += left
                    log.warning("daily LLM token budget low for every model; %d match(es) "
                                "deferred to the next run", left)
                    break
                t0 = time.monotonic()
                try:
                    res = llm.ask(AGENT, SYSTEM, b.prompt(), TeamNewsOutput,
                                  check=lambda out, b=b: check_output(out, b))
                    records = list(res.value.records)
                    consecutive_failures = 0
                except LLMError as exc:
                    if exc.last_value is None:  # no usable reply at all: retry next run
                        stats["llm_failed"] += 1
                        log.warning("%s: %s", label, exc)
                        consecutive_failures += 1
                        if consecutive_failures >= 2:
                            log.warning("LLM provider failing; stopping this run (the "
                                        "remaining matches are retried next run)")
                            break
                        continue
                    records = valid_records(exc.last_value, b)
                    consecutive_failures = 0  # the provider answered
                    stats["partial_extractions"] += 1
                    log.warning("%s: %s; keeping %d valid records", label, exc, len(records))
                llm_seconds.append(time.monotonic() - t0)
                stats["llm_calls"] += 1
                stats["records_extracted"] += len(records)
                stats.update(store_records(s, b, records, now, dry_run))
                # Commit each match before marking it done, so a stopped run keeps the
                # records of every finished match and never skips an unsaved one later.
                s.commit()
                mark_extracted(b, state, now)
            if not dry_run:
                stats.update(refresh_holds(s, now, load_bookmakers().sharp))
            else:
                s.rollback()
    finally:
        if own_fetcher:
            fetcher.__exit__(None, None, None)
    if llm_seconds:
        stats["llm_minutes_per_match"] = round(sum(llm_seconds) / len(llm_seconds) / 60, 2)
    if llm is not None:
        stats["llm_cost_usd"] = round(llm.total_cost(), 6)
    totals = dict(stats)
    print(f"{'[dry-run] ' if dry_run else ''}team news: {totals}")
    return totals


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Team-news agent (injuries -> news holds).")
    parser.add_argument("--hours", type=float, default=36)
    parser.add_argument("--leagues", nargs="*", default=list(LEAGUES), choices=list(LEAGUES))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    run(args.hours, args.leagues, args.dry_run)


if __name__ == "__main__":
    main()
