"""News holds: deterministic rule that removes value bets after key-player news.

User decision 2026-11-19 (Phase 5; exception 2 in reports/pricing_notes.md). A value bet is held
when key-player news for its match arrived after the sharp price that judged it:

- **status_change**: a key player's availability changes (any source: FPL feed or team-news
  records). The first record of a key player as out/doubtful also counts. The event time is the
  record's ``taken_at``.
- **lineup_omission**: a confirmed lineup (11 starters, ingest/lineups.py) leaves a key player out
  of the starting XI, unless he was already recorded as out before that lineup. Only the first
  snapshot that omits him counts. The event time is the lineup's ``taken_at``.

"Key" = the player's latest record that has an importance says 'key': FPL rows (by code, from his
share of league starts) or team-news records (LLM, from Sports Mole). Unverified records count
too: a hold only ever removes bets, so a record whose quote failed the evidence check may trigger
one (it is still never shown on the site as fact).

A bet is held while an event for its match has ``event_at`` > the bet's deciding sharp
``taken_at``. It needs no explicit release: once a sharp price taken after the event exists, the
next pricing run judges the book price with it (``price_upcoming`` uses the sharp price closest
to the book price, within 2 h) and the bet stands or falls on that. ``release_holds`` stamps
``released_at`` on a stored hold when such a sharp price exists (Pinnacle, or a Kalshi midpoint
with every spread <= 6 cents, as in the decision rule).
"""

from __future__ import annotations

import logging
import unicodedata
from collections import defaultdict
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime

import pandas as pd
from sqlalchemy import and_, or_, select
from sqlalchemy.orm import Session

from oddsmaker.db.append_only import dialect_insert
from oddsmaker.db.models import Injury, Lineup, Match, NewsHold, OddsSnapshot, Pick, Prediction
from oddsmaker.features.live import DECISION_MAX_SPREAD

log = logging.getLogger(__name__)

TEAM_NEWS_SOURCE = "team_news"
KEY = "key"
NEWS_HOLD = "news_hold"  # pricing flag for a held outcome
UNAVAILABLE = ("out", "doubtful")


@dataclass(frozen=True)
class NewsEvent:
    match_id: int
    team_id: str
    player: str
    trigger: str  # status_change | lineup_omission
    event_at: datetime
    injury_id: int | None = None
    lineup_taken_at: datetime | None = None
    detail: str = ""


# --- player names ----------------------------------------------------------------------------

def normalize_name(name: str) -> str:
    """'Martin Ødegaard' -> 'martin odegaard'. Accents and punctuation removed."""
    s = unicodedata.normalize("NFKD", name.replace("ø", "o").replace("Ø", "O"))
    s = "".join(c for c in s if not unicodedata.combining(c))
    s = "".join(c if c.isalnum() else " " for c in s.lower())
    return " ".join(s.split())


def same_player(a: str, b: str) -> bool:
    """Exact normalised match, or same surname with a compatible first name / mononym.

    'Bukayo Saka' ~ 'B. Saka' ~ 'Saka'; 'Gabriel Jesus' !~ 'Gabriel Martinelli'.
    """
    na, nb = normalize_name(a), normalize_name(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    ta, tb = na.split(), nb.split()
    if len(ta) >= 2 and sorted(ta) == sorted(tb):
        return True  # same words, other order: 'Mitoma Kaoru' ~ 'Kaoru Mitoma'
    short, long_ = sorted((ta, tb), key=len)
    if (len(short) >= 2 and len(long_) > len(short) and short[0] == long_[0]
            and set(short) <= set(long_)):
        return True  # 'David Raya' ~ 'David Raya Martin' (FPL often lists full names)
    if ta[-1] != tb[-1]:
        return False
    if len(ta) == 1 or len(tb) == 1:
        return True
    return ta[0][0] == tb[0][0]


# --- events ----------------------------------------------------------------------------------

def _injury_rows(session: Session, team_ids: Iterable[str], as_of: datetime) -> list[Injury]:
    q = (select(Injury).where(Injury.team_id.in_(list(team_ids)), Injury.taken_at <= as_of)
         .order_by(Injury.taken_at, Injury.id))
    return list(session.scalars(q))


def key_players(rows: list[Injury], team_id: str, as_of: datetime) -> list[str]:
    """Players whose latest record with an importance (taken_at <= as_of) marks them 'key'.

    Importance comes from FPL rows (code: share of league starts) and team-news records (LLM,
    Sports Mole). Names are matched across sources with ``same_player``.
    """
    latest: list[Injury] = []  # one per player, newest wins
    for r in rows:  # time order
        if r.team_id != team_id or r.importance is None or r.taken_at > as_of:
            continue
        latest = [x for x in latest if not same_player(x.player, r.player)] + [r]
    return [r.player for r in latest if r.importance == KEY]


def _canonical(player: str, keys: list[str]) -> str | None:
    return next((k for k in keys if same_player(player, k)), None)


def news_events(session: Session, match_ids: Iterable[int], as_of: datetime
                ) -> dict[int, list[NewsEvent]]:
    """Key-player news events per match, using only rows taken at or before ``as_of``."""
    matches = list(session.scalars(select(Match).where(Match.id.in_(list(match_ids)))))
    if not matches:
        return {}
    teams = {t for m in matches for t in (m.home_id, m.away_id)}
    rows = _injury_rows(session, teams, as_of)
    status_events: dict[str, list[tuple[NewsEvent, str]]] = defaultdict(list)
    keys_by_team = {t: key_players(rows, t, as_of) for t in teams}
    last_status: dict[tuple[str, str], str] = {}
    status_at: dict[tuple[str, str], list[tuple[datetime, str]]] = defaultdict(list)
    for r in rows:  # time order
        player = _canonical(r.player, keys_by_team[r.team_id])
        if player is None:
            continue
        k = (r.team_id, player)
        status_at[k].append((r.taken_at, r.status))
        prev = last_status.get(k)
        last_status[k] = r.status
        if r.status == prev or (prev is None and r.status not in UNAVAILABLE):
            continue
        ev = NewsEvent(0, r.team_id, player, "status_change", r.taken_at, injury_id=r.id,
                       detail=f"{prev or 'no record'} -> {r.status}"
                              + (f" ({r.source}, confidence {r.confidence:g})"
                                 if r.confidence is not None else ""))
        status_events[r.team_id].append((ev, player))

    out: dict[int, list[NewsEvent]] = {}
    for m in matches:
        evs = []
        for team in (m.home_id, m.away_id):
            evs += [NewsEvent(m.id, e.team_id, e.player, e.trigger, e.event_at, e.injury_id,
                              None, e.detail)
                    for e, _ in status_events.get(team, []) if e.event_at < m.kickoff_utc]
            evs += _lineup_events(session, m, team, keys_by_team[team], status_at, as_of)
        out[m.id] = sorted(evs, key=lambda e: e.event_at)
    return out


def _lineup_events(session: Session, m: Match, team: str, keys: list[str],
                   status_at: dict, as_of: datetime) -> list[NewsEvent]:
    if not keys:
        return []
    q = select(Lineup.taken_at, Lineup.player, Lineup.starter).where(
        Lineup.match_id == m.id, Lineup.team_id == team, Lineup.taken_at <= as_of)
    snaps: dict[datetime, list[str]] = defaultdict(list)
    for taken, player, starter in session.execute(q):
        snaps[taken]  # register the snapshot even if (impossibly) no starter rows
        if starter:
            snaps[taken].append(player)
    events, omitted_before = [], set()
    for taken in sorted(snaps):
        starters = snaps[taken]
        omitted_now = set()
        for p in keys:
            if any(same_player(p, s) for s in starters):
                continue
            known = [st for t, st in status_at.get((team, p), []) if t < taken]
            if known and known[-1] == "out":
                continue  # already known out: the lineup tells us nothing new
            omitted_now.add(p)
            if p not in omitted_before:
                events.append(NewsEvent(m.id, team, p, "lineup_omission", taken,
                                        lineup_taken_at=taken,
                                        detail="not in the confirmed starting XI"))
        omitted_before = omitted_now
    return events


def events_after(events: Iterable[NewsEvent], sharp_taken_at) -> list[NewsEvent]:
    """Events newer than the sharp price that judged a bet (these hold it)."""
    if sharp_taken_at is None or pd.isna(sharp_taken_at):
        return list(events)  # no known sharp time: hold on any news
    t = pd.Timestamp(sharp_taken_at)
    return [e for e in events if pd.Timestamp(e.event_at) > t]


# --- storage ---------------------------------------------------------------------------------

def record_holds(session: Session, prediction_id: int | None, match_id: int,
                 held: dict[str, list[NewsEvent]], sharp: dict[str, tuple[str | None, object]],
                 now: datetime) -> int:
    """Store one hold row per (match, news event); an event already stored (e.g. for an earlier
    prediction) is left as is. ``held``: outcome -> events holding it; ``sharp``: outcome ->
    (sharp_source, sharp_taken_at) that judged the held bet. Idempotent."""
    by_event: dict[NewsEvent, list[str]] = defaultdict(list)
    for outcome, evs in held.items():
        for e in evs:
            by_event[e].append(outcome)
    rows = []
    for e, outcomes in by_event.items():
        src, taken = sharp[sorted(outcomes)[0]]
        taken = None if taken is None or pd.isna(taken) else pd.Timestamp(taken).to_pydatetime()
        rows.append(dict(match_id=match_id, team_id=e.team_id, player=e.player,
                         trigger=e.trigger, injury_id=e.injury_id,
                         lineup_taken_at=e.lineup_taken_at, event_at=e.event_at,
                         prediction_id=prediction_id, held_outcomes=",".join(sorted(outcomes)),
                         sharp_source=src, sharp_taken_at=taken, created_at=now))
    if not rows:
        return 0
    stmt = dialect_insert(session, NewsHold).values(rows).on_conflict_do_nothing(
        index_elements=["match_id", "trigger", "team_id", "player", "event_at"])
    return session.execute(stmt).rowcount or 0


def _sharp_after(session: Session, match_id: int, after: datetime, now: datetime,
                 sharp_book: str) -> datetime | None:
    spread_ok = and_(*[c <= DECISION_MAX_SPREAD + 1e-9 for c in (
        OddsSnapshot.spread_home, OddsSnapshot.spread_draw, OddsSnapshot.spread_away)])
    q = select(OddsSnapshot.taken_at).where(
        OddsSnapshot.match_id == match_id, OddsSnapshot.taken_at > after,
        OddsSnapshot.taken_at <= now, OddsSnapshot.kind.in_(("opening", "pre_close")),
        or_(and_(OddsSnapshot.source == "odds_api", OddsSnapshot.bookmaker == sharp_book),
            and_(OddsSnapshot.source == "kalshi", spread_ok))
    ).order_by(OddsSnapshot.taken_at).limit(1)
    return session.execute(q).scalar()


def release_holds(session: Session, now: datetime, sharp_book: str = "pinnacle") -> int:
    """Stamp released_at on active holds that now have a sharp price newer than their news."""
    n = 0
    q = (select(NewsHold).join(Match, Match.id == NewsHold.match_id)
         .where(NewsHold.released_at.is_(None), Match.kickoff_utc > now))
    for h in session.scalars(q):  # holds on matches already kicked off stay as they were
        t = _sharp_after(session, h.match_id, h.event_at, now, sharp_book)
        if t is not None:
            h.released_at, h.release_sharp_taken_at = now, t
            n += 1
    session.flush()
    return n


# --- current value bets ----------------------------------------------------------------------

@dataclass(frozen=True)
class CurrentBet:
    pick: Pick
    prediction: Prediction
    match: Match
    held_by: tuple[NewsEvent, ...]  # empty = the bet stands


def current_bets(session: Session, now: datetime, horizon_days: float = 14) -> list[CurrentBet]:
    """Picks of each upcoming match's latest prediction, with any news events holding them."""
    matches = list(session.scalars(select(Match).where(
        Match.status == "scheduled", Match.kickoff_utc > now,
        Match.kickoff_utc <= now + pd.Timedelta(days=horizon_days).to_pytimedelta())))
    if not matches:
        return []
    events = news_events(session, [m.id for m in matches], now)
    out = []
    for m in matches:
        pred = session.scalars(select(Prediction).where(
            Prediction.match_id == m.id, Prediction.created_at <= now)
            .order_by(Prediction.created_at.desc(), Prediction.id.desc()).limit(1)).first()
        if pred is None:
            continue
        for p in session.scalars(select(Pick).where(Pick.prediction_id == pred.id)
                                 .order_by(Pick.outcome)):
            out.append(CurrentBet(p, pred, m, tuple(events_after(events.get(m.id, []),
                                                                 p.sharp_taken_at))))
    return out


def refresh_holds(session: Session, now: datetime, sharp_book: str = "pinnacle") -> dict:
    """Record holds for current value bets hit by news (so the site shows them before the next
    pricing run), then stamp releases. Returns counts."""
    stored = 0
    by_pred: dict[int, list[CurrentBet]] = defaultdict(list)
    for b in current_bets(session, now):
        if b.held_by:
            by_pred[b.prediction.id].append(b)
    for pred_id, bets in by_pred.items():
        held = {b.pick.outcome: list(b.held_by) for b in bets}
        sharp = {b.pick.outcome: (b.pick.sharp_source, b.pick.sharp_taken_at) for b in bets}
        stored += record_holds(session, pred_id, bets[0].match.id, held, sharp, now)
    released = release_holds(session, now, sharp_book)
    return {"holds_stored": stored, "holds_released": released,
            "held_bets": sum(len(v) for v in by_pred.values())}
