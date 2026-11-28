"""Team-news agent: injury / availability records for matches in the next 48 hours.

Run: python -m oddsmaker.agents.team_news [--hours 48] [--leagues EPL ..] [--dry-run]

Pipeline (the LLM only extracts; deterministic code validates, stores and applies the rule):
1. Gather, per scheduled match kicking off within --hours:
   - FPL feed records already in `injuries` (EPL; written by ingest/fpl_injuries.py);
   - the latest confirmed ESPN lineup in `lineups` (context only, never cited);
   - pages from config/news_sources.yaml (owner-approved only), fetched with Playwright
     (ingest/pages.py: robots.txt, >= 3 s spacing, cached, at most once a day).
2. If that evidence changed since the last successful extraction for the match (hash in
   data/cache/team_news/), ask the LLM for one record per player: player, team, status
   (out/doubtful/available), reason, expected return, importance (key/rotation/fringe),
   source URL and confidence.
3. Validate each record deterministically: the team is one of the two teams, the source URL is
   one of the citable sources given, and the player's name appears in that source's text.
   Invalid records go back to the model as feedback (retry); after the last attempt only the
   valid ones are kept.
4. Store changes only (status or importance differs from the player's last team-news record) in
   `injuries` with source='team_news'. applied = confidence >= 0.7: only those records may be
   shown on the site as fact.
5. Refresh news holds (pricing/news_hold.py): current value bets whose sharp price predates
   new key-player news are held until a newer sharp price arrives.

Never used for backtests: LLM output exists only for live matches.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Literal
from urllib.parse import urlsplit

import yaml
from pydantic import BaseModel, Field
from sqlalchemy import or_, select
from sqlalchemy.orm import Session

from oddsmaker.agents.llm import LLM, LLMError, get_llm
from oddsmaker.config import CACHE_DIR, LEAGUES, REPO_ROOT
from oddsmaker.db.models import Injury, Lineup, Match, Team
from oddsmaker.ingest.common import PRICEABLE_STATUS
from oddsmaker.ingest.fpl_injuries import SOURCE_URL as FPL_URL
from oddsmaker.pricing.news_hold import TEAM_NEWS_SOURCE, normalize_name, refresh_holds

log = logging.getLogger(__name__)

AGENT = "team_news"
NEWS_SOURCES_YAML = REPO_ROOT / "config" / "news_sources.yaml"
STATE_DIR = CACHE_DIR / "team_news"
DISPLAY_MIN_CONFIDENCE = 0.7
MAX_PAGE_CHARS = 40_000  # per page sent to the LLM; longer pages are cut to team mentions
FPL_RECENT = timedelta(days=7)  # 'available' FPL records this recent are sent (returns)
REASON_MAX = 80  # chars; a short fact such as "hamstring injury", never a quoted passage
RETURN_MAX = 40  # chars; e.g. "early December"


# --- config ----------------------------------------------------------------------------------

class NewsSource(BaseModel):
    name: str
    leagues: list[str]
    url: str  # for kind espn_injuries: a template with {espn} (the league's ESPN slug)
    kind: Literal["page", "index", "espn_injuries"] = "page"
    max_links: int = Field(2, ge=1, le=5)
    link_must_contain: str | None = None  # index only: followed links must contain this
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
    confidence: float = Field(ge=0.0, le=1.0)


class TeamNewsOutput(BaseModel):
    records: list[PlayerRecord]


SYSTEM = """You extract football (soccer) team news into structured records.

You receive one upcoming match, its two teams, and evidence: citable sources (each with a
source_url and its text) and context that must not be cited (a confirmed lineup, if any).

Return one record per player who is mentioned in a citable source as injured, ill, suspended,
doubtful, or returning to availability. For each record:
- player: the name as written in the source.
- team: exactly one of the two team names given.
- status: "out" (will not play), "doubtful" (may miss the match, e.g. a fitness test or a
  25-75% chance), or "available" (fit / returned).
- reason: the stated reason in a few words (e.g. "hamstring injury", "suspension"), at most
  80 characters, in your own words; never copy a sentence from the source. Or null.
- expected_return: as stated in the source, in a few words (e.g. "early December"), at most 40
  characters, or null. Never invent one.
- importance: "key" (a regular starter whose absence matters), "rotation" (plays often but not
  always), or "fringe" (rarely plays). Judge from the sources and the lineup context.
- source_url: the source_url of the citable source that states the status. Must be copied
  exactly from the list.
- confidence: from 0 to 1, how sure you are that the record is correct and current for this
  match, based only on the cited text (stale, vague or conflicting text -> lower).

Rules: only players of these two teams; only facts stated in the citable sources; no player
twice; no records for players merely listed as available in a lineup. Return {"records": []}
when there is nothing to report."""


# --- evidence --------------------------------------------------------------------------------

@dataclass
class Evidence:
    url: str
    kind: str  # fpl | page
    text: str


@dataclass
class MatchBundle:
    match: Match
    home_name: str
    away_name: str
    citable: list[Evidence] = field(default_factory=list)
    lineup_context: str = ""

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
                 "CITABLE SOURCES:"]
        for e in self.citable:
            parts += [f"--- source_url: {e.url} ({e.kind})", e.text, ""]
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


def fpl_evidence(session: Session, match: Match, names: dict[str, str],
                 now: datetime) -> Evidence | None:
    """The FPL feed's latest record per player for both teams (unavailable, or a recent return)."""
    q = (select(Injury).where(Injury.team_id.in_((match.home_id, match.away_id)),
                              Injury.source_url == FPL_URL,
                              or_(Injury.source == "fpl", Injury.source.is_(None)),
                              Injury.taken_at <= now)
         .order_by(Injury.taken_at, Injury.id))
    latest: dict[tuple[str, str], Injury] = {}
    for r in session.scalars(q):
        latest[(r.team_id, r.player)] = r
    lines = []
    for (team, player), r in sorted(latest.items()):
        if r.status == "available" and now - r.taken_at > FPL_RECENT:
            continue
        lines.append(f"{player} ({names[team]}): FPL status {r.status}; news: "
                     f"{r.reason or '(none)'}; updated {r.taken_at:%Y-%m-%d}")
    if not lines:
        return None
    return Evidence(FPL_URL, "fpl", "\n".join(lines))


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


# --- ESPN injuries JSON (owner-approved 2026-11-27) --------------------------------------------
# The endpoint returned "injuries": [] for every league when it was approved, so the entry
# layout below follows ESPN's injuries feeds for other sports and is parsed defensively: an
# empty list, a missing key or an unexpected shape gives no evidence, never an error.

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
    """[{team, player, status, comment, return_date}] from an ESPN injuries payload."""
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
                        "comment": e.get("shortComment") or e.get("longComment") or "",
                        "type": details.get("type") or "",
                        "return_date": details.get("returnDate") or ""})
    return out


def espn_injury_evidence(src: NewsSource, match: Match, home: list[str], away: list[str],
                         espn: EspnInjuries) -> Evidence | None:
    slug = LEAGUES[match.league].espn
    rows = parse_espn_injuries(espn.league(slug))
    norm = {normalize_name(n) for n in home + away}
    lines = [f"{r['player']} ({r['team']}): ESPN status {r['status'] or '(none)'}; "
             f"{r['type'] or ''} {r['comment']}".strip()
             + (f"; return date {r['return_date']}" if r["return_date"] else "")
             for r in rows if normalize_name(r["team"]) in norm]
    if not lines:
        return None
    return Evidence(src.url.format(espn=slug), "espn_injuries", "\n".join(lines))


def page_evidence(sources: list[NewsSource], match: Match, home: list[str], away: list[str],
                  fetcher, espn: EspnInjuries | None = None) -> list[Evidence]:
    out = []
    for src in sources:
        if match.league not in src.leagues:
            continue
        if src.kind == "espn_injuries":
            ev = espn_injury_evidence(src, match, home, away, espn) if espn else None
            if ev:
                out.append(ev)
            continue
        if fetcher is None:
            continue
        page = fetcher.fetch(src.url)
        if page is None:
            continue
        if src.kind == "page":
            out.append(Evidence(page.url, "page", trim_page(page.text, home + away)))
            continue
        followed = []
        host = urlsplit(src.url).netloc
        for link in page.links:
            blob = f"{link.get('text', '')} {link.get('href', '').replace('-', ' ')}"
            href = link.get("href", "")
            if urlsplit(href).netloc != host:  # never leave the approved site
                continue
            if src.link_must_contain and src.link_must_contain not in href:
                continue
            if (href and href not in followed and _mentions_team(blob, home)
                    and _mentions_team(blob, away)):
                followed.append(href)
            if len(followed) >= src.max_links:
                break
        for href in followed:
            sub = fetcher.fetch(href)
            if sub is not None:
                out.append(Evidence(sub.url, "page", trim_page(sub.text, home + away)))
    return out


def team_aliases(session: Session, team_id: str) -> list[str]:
    from oddsmaker.db.models import TeamAlias

    names = {a for a in session.scalars(select(TeamAlias.alias).where(
        TeamAlias.team_id == team_id))}
    t = session.get(Team, team_id)
    if t is not None:
        names.add(t.name)
    return sorted(names)


def gather(session: Session, now: datetime, hours: float, leagues: list[str],
           sources: list[NewsSource], fetcher, espn: EspnInjuries | None = None
           ) -> list[MatchBundle]:
    bundles = []
    for m in candidate_matches(session, now, hours, leagues):
        names = {}
        for tid in (m.home_id, m.away_id):
            t = session.get(Team, tid)
            names[tid] = t.name if t is not None else tid
        b = MatchBundle(m, names[m.home_id], names[m.away_id])
        if m.league == "EPL":
            ev = fpl_evidence(session, m, names, now)
            if ev:
                b.citable.append(ev)
        if sources:
            b.citable += page_evidence(sources, m, team_aliases(session, m.home_id),
                                       team_aliases(session, m.away_id), fetcher, espn)
        b.lineup_context = lineup_context(session, m, names)
        bundles.append(b)
    return bundles


# --- validation and storage ------------------------------------------------------------------

def record_problems(rec: PlayerRecord, bundle: MatchBundle) -> list[str]:
    problems = []
    if normalize_name(rec.team) not in bundle.team_ids():
        problems.append(f"{rec.player}: team {rec.team!r} is not "
                        f"{bundle.home_name!r} or {bundle.away_name!r}")
    src = next((e for e in bundle.citable if e.url == rec.source_url), None)
    if src is None:
        problems.append(f"{rec.player}: source_url {rec.source_url!r} is not one of the "
                        "citable sources")
    else:
        text = normalize_name(src.text)
        full, last = normalize_name(rec.player), normalize_name(rec.player).split()[-1:]
        if full not in text and not (last and f" {last[0]} " in f" {text} "):
            problems.append(f"{rec.player}: name not found in {rec.source_url}")
    return problems


def check_output(out: TeamNewsOutput, bundle: MatchBundle) -> list[str]:
    problems, seen = [], set()
    for rec in out.records:
        problems += record_problems(rec, bundle)
        key = (normalize_name(rec.team), normalize_name(rec.player))
        if key in seen:
            problems.append(f"{rec.player}: listed twice")
        seen.add(key)
    return problems


def valid_records(out: TeamNewsOutput | None, bundle: MatchBundle) -> list[PlayerRecord]:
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


def latest_team_news(session: Session, team_ids: tuple[str, str]) -> dict[tuple[str, str], Injury]:
    q = (select(Injury).where(Injury.team_id.in_(team_ids), Injury.source == TEAM_NEWS_SOURCE)
         .order_by(Injury.taken_at, Injury.id))
    return {(r.team_id, normalize_name(r.player)): r for r in session.scalars(q)}


def store_records(session: Session, bundle: MatchBundle, records: list[PlayerRecord],
                  now: datetime, dry_run: bool = False) -> Counter:
    stats = Counter()
    m = bundle.match
    latest = latest_team_news(session, (m.home_id, m.away_id))
    ids = bundle.team_ids()
    for rec in records:
        team_id = ids[normalize_name(rec.team)]
        prev = latest.get((team_id, normalize_name(rec.player)))
        if prev and (prev.status, prev.importance) == (rec.status, rec.importance):
            stats["unchanged"] += 1
            continue
        stats["new_records"] += 1
        stats[f"conf>={DISPLAY_MIN_CONFIDENCE}" if rec.confidence >= DISPLAY_MIN_CONFIDENCE
              else "low_confidence"] += 1
        if not dry_run:
            session.add(Injury(
                match_id=m.id, team_id=team_id, player=rec.player, status=rec.status,
                reason=rec.reason, importance=rec.importance, source_url=rec.source_url,
                confidence=rec.confidence, applied=rec.confidence >= DISPLAY_MIN_CONFIDENCE,
                taken_at=now, expected_return=rec.expected_return, source=TEAM_NEWS_SOURCE))
    session.flush()
    return stats


def _state_path(match_id: int, state_dir: Path) -> Path:
    return state_dir / f"match-{match_id}.json"


def already_extracted(bundle: MatchBundle, state_dir: Path) -> bool:
    p = _state_path(bundle.match.id, state_dir)
    return p.exists() and json.loads(p.read_text(encoding="utf-8")).get("digest") == bundle.digest()


def mark_extracted(bundle: MatchBundle, state_dir: Path, now: datetime) -> None:
    p = _state_path(bundle.match.id, state_dir)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps({"digest": bundle.digest(), "at": now.isoformat()}), encoding="utf-8")


# --- job -------------------------------------------------------------------------------------

def run(hours: float = 48, leagues: list[str] | None = None, dry_run: bool = False, engine=None,
        now: datetime | None = None, llm: LLM | None = None, fetcher=None,
        sources: list[NewsSource] | None = None, state_dir: Path = STATE_DIR,
        espn: EspnInjuries | None = None) -> dict:
    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine, session_scope
    from oddsmaker.ingest.odds_api import load_bookmakers

    leagues = leagues or list(LEAGUES)
    now = now or datetime.now(UTC)
    sources = load_news_sources() if sources is None else sources
    engine = engine or get_engine()
    create_all(engine)
    stats = Counter(sources=len(sources))
    own_fetcher = fetcher is None and any(x.kind in ("page", "index") for x in sources)
    if espn is None and any(x.kind == "espn_injuries" for x in sources):
        espn = EspnInjuries()
    if own_fetcher:
        from oddsmaker.ingest.pages import PlaywrightFetcher

        fetcher = PlaywrightFetcher().__enter__()
    try:
        with session_scope(engine) as s:
            if own_fetcher:
                fetcher.purge_text_older_than(timedelta(days=2))
            bundles = gather(s, now, hours, leagues, sources, fetcher, espn)
            stats["matches_with_page"] = sum(
                any(e.kind == "page" for e in b.citable) for b in bundles)
            stats["matches_with_espn_injuries"] = sum(
                any(e.kind == "espn_injuries" for e in b.citable) for b in bundles)
            stats["matches"] = len(bundles)
            consecutive_failures = 0
            for b in bundles:
                label = f"{b.home_name} v {b.away_name}"
                if not b.citable:
                    stats["no_evidence"] += 1
                    continue
                if already_extracted(b, state_dir):
                    stats["evidence_unchanged"] += 1
                    continue
                if dry_run:  # a dry run never spends LLM tokens
                    stats["would_call_llm"] += 1
                    continue
                llm = llm or get_llm()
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
                    stats["partial_extractions"] += 1
                    log.warning("%s: %s; keeping %d valid records", label, exc, len(records))
                stats["llm_calls"] += 1
                stats["records_extracted"] += len(records)
                stats.update(store_records(s, b, records, now, dry_run))
                if not dry_run:
                    # Commit each match before marking it done, so a stopped run keeps the
                    # records of every finished match and never skips an unsaved one later.
                    s.commit()
                    mark_extracted(b, state_dir, now)
            if not dry_run:
                stats.update(refresh_holds(s, now, load_bookmakers().sharp))
            else:
                s.rollback()
    finally:
        if own_fetcher:
            fetcher.__exit__(None, None, None)
    if llm is not None:
        stats["llm_cost_usd"] = round(llm.total_cost(), 6)
    totals = dict(stats)
    print(f"{'[dry-run] ' if dry_run else ''}team news: {totals}")
    return totals


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Team-news agent (injuries -> news holds).")
    parser.add_argument("--hours", type=float, default=48)
    parser.add_argument("--leagues", nargs="*", default=list(LEAGUES), choices=list(LEAGUES))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    run(args.hours, args.leagues, args.dry_run)


if __name__ == "__main__":
    main()
