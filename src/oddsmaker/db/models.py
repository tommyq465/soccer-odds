"""SQLAlchemy models for the core tables in CLAUDE.md.

Odds are stored as decimal odds. All datetimes are stored and returned as timezone-aware UTC.
History tables odds_snapshots and predictions are append-only (enforced in
db/append_only.py, registered from db/__init__.py).
"""

from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Integer,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column


def utcnow() -> datetime:
    return datetime.now(UTC)


class UTCDateTime(TypeDecorator):
    """Stores datetimes as UTC; returns tz-aware UTC (SQLite drops tzinfo otherwise)."""

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_bind_param(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            raise ValueError("naive datetime; pass a timezone-aware UTC datetime")
        return value.astimezone(UTC)

    def process_result_value(self, value, dialect):
        if value is None:
            return None
        if value.tzinfo is None:
            return value.replace(tzinfo=UTC)
        return value.astimezone(UTC)


class Base(DeclarativeBase):
    pass


ODDS_KINDS = ("opening", "pre_close", "live", "closing")


class Team(Base):
    __tablename__ = "teams"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)  # canonical slug
    name: Mapped[str] = mapped_column(String(128))
    league: Mapped[str] = mapped_column(String(16), index=True)


class TeamAlias(Base):
    __tablename__ = "team_aliases"

    alias: Mapped[str] = mapped_column(String(128), primary_key=True)
    source: Mapped[str] = mapped_column(String(32), primary_key=True)
    team_id: Mapped[str] = mapped_column(ForeignKey("teams.id"), index=True)


class Match(Base):
    __tablename__ = "matches"
    __table_args__ = (
        UniqueConstraint("league", "season", "home_id", "away_id", name="uq_match_natural"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    league: Mapped[str] = mapped_column(String(16), index=True)
    season: Mapped[str] = mapped_column(String(8), index=True)  # e.g. "2526"
    kickoff_utc: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    home_id: Mapped[str] = mapped_column(ForeignKey("teams.id"))
    away_id: Mapped[str] = mapped_column(ForeignKey("teams.id"))
    home_goals: Mapped[int | None] = mapped_column(Integer)
    away_goals: Mapped[int | None] = mapped_column(Integer)
    # Full-time shots and shots on target (football-data.co.uk HS/AS/HST/AST). Post-match stats,
    # like goals: features may only use them for matches that kicked off before the one priced.
    home_shots: Mapped[int | None] = mapped_column(Integer)
    away_shots: Mapped[int | None] = mapped_column(Integer)
    home_sot: Mapped[int | None] = mapped_column(Integer)
    away_sot: Mapped[int | None] = mapped_column(Integer)
    status: Mapped[str] = mapped_column(String(16), default="scheduled")


class MatchXG(Base):
    __tablename__ = "match_xg"

    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), primary_key=True)
    source: Mapped[str] = mapped_column(String(32), primary_key=True)
    home_xg: Mapped[float] = mapped_column(Float)
    away_xg: Mapped[float] = mapped_column(Float)


class OddsSnapshot(Base):
    __tablename__ = "odds_snapshots"
    __table_args__ = (
        UniqueConstraint(
            "match_id", "source", "bookmaker", "kind", "taken_at", name="uq_odds_snapshot"
        ),
        CheckConstraint(f"kind IN {ODDS_KINDS}", name="ck_odds_kind"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True)
    source: Mapped[str] = mapped_column(String(32))
    bookmaker: Mapped[str] = mapped_column(String(64))
    kind: Mapped[str] = mapped_column(String(16))
    taken_at: Mapped[datetime] = mapped_column(UTCDateTime)
    home: Mapped[float | None] = mapped_column(Float)
    draw: Mapped[float | None] = mapped_column(Float)
    away: Mapped[float | None] = mapped_column(Float)
    # Bid-ask spread per outcome in dollars (exchange prices such as Kalshi only; NULL otherwise).
    # home/draw/away then hold 1/midpoint as decimal odds.
    spread_home: Mapped[float | None] = mapped_column(Float)
    spread_draw: Mapped[float | None] = mapped_column(Float)
    spread_away: Mapped[float | None] = mapped_column(Float)


class Lineup(Base):
    """One player in a confirmed lineup snapshot. Append-only: a changed lineup is a new snapshot
    (new taken_at), never an edit."""

    __tablename__ = "lineups"
    __table_args__ = (
        UniqueConstraint("match_id", "team_id", "source", "player_ref", "taken_at",
                         name="uq_lineup_player"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True)
    team_id: Mapped[str] = mapped_column(ForeignKey("teams.id"), index=True)
    player: Mapped[str] = mapped_column(String(128))
    player_ref: Mapped[str] = mapped_column(String(64))  # the source's player id
    position: Mapped[str | None] = mapped_column(String(32))
    starter: Mapped[bool] = mapped_column(Boolean)
    formation: Mapped[str | None] = mapped_column(String(16))
    source: Mapped[str] = mapped_column(String(32))
    taken_at: Mapped[datetime] = mapped_column(UTCDateTime)


class Injury(Base):
    __tablename__ = "injuries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    match_id: Mapped[int | None] = mapped_column(ForeignKey("matches.id"), index=True)
    team_id: Mapped[str] = mapped_column(ForeignKey("teams.id"), index=True)
    player: Mapped[str] = mapped_column(String(128))
    status: Mapped[str] = mapped_column(String(16))  # out | doubtful | available
    reason: Mapped[str | None] = mapped_column(Text)
    importance: Mapped[str | None] = mapped_column(String(16))  # key | rotation | fringe
    source_url: Mapped[str | None] = mapped_column(Text)
    confidence: Mapped[float | None] = mapped_column(Float)
    # Phase 5: True when the record may be shown on the site as fact (confidence >= 0.7).
    # Low-confidence records are stored and may still trigger a news hold (holds only remove
    # bets), but are never displayed as fact.
    applied: Mapped[bool] = mapped_column(Boolean, default=False)
    taken_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    # Added in Phase 5 (user-approved 2026-11-19). NULL on older rows.
    expected_return: Mapped[str | None] = mapped_column(Text)  # free text, e.g. "early December"
    # Who wrote the row: 'fpl' (structured FPL feed, ingest/fpl_injuries.py) or 'team_news'
    # (LLM extraction validated by agents/team_news.py). NULL on pre-Phase-5 FPL rows.
    source: Mapped[str | None] = mapped_column(String(32))


HOLD_TRIGGERS = ("status_change", "lineup_omission")


class NewsHold(Base):
    """A value bet held back because key-player news arrived after the sharp price behind it.

    Deterministic (pricing/news_hold.py). One row per (match, news event); prediction_id is the
    first prediction whose value bet the event held (later predictions add no row). A hold is
    active until a sharp price taken after ``event_at`` exists; then ``released_at`` and
    ``release_sharp_taken_at`` are filled in (the only columns ever updated). Added in Phase 5
    (user-approved 2026-11-19).
    """

    __tablename__ = "news_holds"
    __table_args__ = (
        UniqueConstraint("match_id", "trigger", "team_id", "player", "event_at",
                         name="uq_news_hold"),
        CheckConstraint(f"trigger IN {HOLD_TRIGGERS}", name="ck_hold_trigger"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True)
    team_id: Mapped[str] = mapped_column(ForeignKey("teams.id"))
    player: Mapped[str] = mapped_column(String(128))
    trigger: Mapped[str] = mapped_column(String(16))
    injury_id: Mapped[int | None] = mapped_column(ForeignKey("injuries.id"))
    lineup_taken_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    event_at: Mapped[datetime] = mapped_column(UTCDateTime)  # when we learned the news
    prediction_id: Mapped[int | None] = mapped_column(ForeignKey("predictions.id"))
    held_outcomes: Mapped[str] = mapped_column(String(8))  # e.g. "H" or "H,A"
    sharp_source: Mapped[str | None] = mapped_column(String(32))  # the stale sharp price
    sharp_taken_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    released_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    release_sharp_taken_at: Mapped[datetime | None] = mapped_column(UTCDateTime)


class Prediction(Base):
    __tablename__ = "predictions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    model_version: Mapped[str] = mapped_column(String(64))
    p_model_h: Mapped[float] = mapped_column(Float)
    p_model_d: Mapped[float] = mapped_column(Float)
    p_model_a: Mapped[float] = mapped_column(Float)
    p_sharp_h: Mapped[float | None] = mapped_column(Float)
    p_sharp_d: Mapped[float | None] = mapped_column(Float)
    p_sharp_a: Mapped[float | None] = mapped_column(Float)
    # Which sharp price p_sharp is ("odds_api:pinnacle" / "kalshi:kalshi") and when it was taken,
    # so the site can show "fair odds as of ...". Added 2026-11-19 (user decision).
    sharp_source: Mapped[str | None] = mapped_column(String(32))
    sharp_taken_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    p_final_h: Mapped[float] = mapped_column(Float)
    p_final_d: Mapped[float] = mapped_column(Float)
    p_final_a: Mapped[float] = mapped_column(Float)
    # The component models behind p_model (elo_dc_avg = their mean), for display only ("Why this
    # price" on the site); they feed nothing. NULL on predictions made before 2026-11-28 and for a
    # component the configured p_model does not use. Added 2026-11-28 (user-approved).
    p_elo_h: Mapped[float | None] = mapped_column(Float)
    p_elo_d: Mapped[float | None] = mapped_column(Float)
    p_elo_a: Mapped[float | None] = mapped_column(Float)
    p_dc_h: Mapped[float | None] = mapped_column(Float)
    p_dc_d: Mapped[float | None] = mapped_column(Float)
    p_dc_a: Mapped[float | None] = mapped_column(Float)


class Pick(Base):
    __tablename__ = "picks"
    __table_args__ = (CheckConstraint("outcome IN ('H', 'D', 'A')", name="ck_pick_outcome"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    prediction_id: Mapped[int] = mapped_column(ForeignKey("predictions.id"), index=True)
    outcome: Mapped[str] = mapped_column(String(1))
    bookmaker: Mapped[str] = mapped_column(String(64))
    price: Mapped[float] = mapped_column(Float)  # decimal odds
    ev: Mapped[float] = mapped_column(Float)
    stake_frac: Mapped[float] = mapped_column(Float)
    # The sharp price that judged this pick (it can differ from the prediction's display p_sharp:
    # value-bet decisions need a sharp price within 2 h of the book price). With the prediction's
    # p_model and the w in its model_version, EV and stake can be recomputed from the DB alone.
    # Added 2026-11-19 (user decision); NULL on older rows.
    sharp_source: Mapped[str | None] = mapped_column(String(32))
    sharp_taken_at: Mapped[datetime | None] = mapped_column(UTCDateTime)
    p_sharp: Mapped[float | None] = mapped_column(Float)  # devigged, for this pick's outcome
    closing_price: Mapped[float | None] = mapped_column(Float)
    clv: Mapped[float | None] = mapped_column(Float)
    result: Mapped[str | None] = mapped_column(String(8))  # win | loss | void
    # The pricing rules version that made this pick (config/pricing.yaml rules_version: v1 = MIN_EV
    # 3%, v2 = 1%). Added 2026-12-04 (user-approved); NULL on older rows, which are v1.
    rules_version: Mapped[str | None] = mapped_column(String(16))


class PickExplanation(Base):
    """The review agent's one-sentence explanation of a value bet, for the site.

    Written by agents/review.py (weekly) after its number check passed; append-only (a later
    review of the same pick adds a row, the site shows the newest). Added in Phase 7
    (user-approved 2026-11-28).
    """

    __tablename__ = "pick_explanations"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    pick_id: Mapped[int] = mapped_column(ForeignKey("picks.id"), index=True)
    sentence: Mapped[str] = mapped_column(Text)
    model: Mapped[str] = mapped_column(String(64))  # the LLM that wrote it
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


class MyBet(Base):
    """A bet the site's owner actually placed, logged on the site's "My bets" page.

    The one table the website writes (exception approved 2026-11-30, docs/site.md), through
    its own database role that can touch nothing else. Edits and deletes are allowed (this is
    the owner's log, not model history). Only the inputs are stored; fair odds, edge, CLV,
    result and profit are worked out from the database when the page loads
    (pricing/my_bets.py). ``viewer`` says whose bet it is: "owner" (one bettor, owner decision
    2026-11-30), so per-viewer separation can be added later without a schema change.
    """

    __tablename__ = "my_bets"
    __table_args__ = (
        CheckConstraint("outcome IN ('H', 'D', 'A')", name="ck_my_bet_outcome"),
        CheckConstraint("price > 1", name="ck_my_bet_price"),
        CheckConstraint("stake > 0", name="ck_my_bet_stake"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    viewer: Mapped[str] = mapped_column(String(64), index=True)
    match_id: Mapped[int] = mapped_column(ForeignKey("matches.id"), index=True)
    outcome: Mapped[str] = mapped_column(String(1))
    bookmaker: Mapped[str] = mapped_column(String(64))
    price: Mapped[float] = mapped_column(Float)  # decimal odds the owner got
    stake: Mapped[float] = mapped_column(Float)  # dollars
    placed_at: Mapped[datetime] = mapped_column(UTCDateTime)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)


# --- run state (Phase 6, user-approved 2026-11-27) ----------------------------------------------
# GitHub Actions runners start empty, so usage logs and small run markers live in the database.

class LLMUsage(Base):
    """One row per LLM attempt (agents/llm.py). The Groq daily budget guard sums these."""

    __tablename__ = "llm_usage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    at: Mapped[datetime] = mapped_column(UTCDateTime, index=True, default=utcnow)
    agent: Mapped[str] = mapped_column(String(32))
    provider: Mapped[str] = mapped_column(String(16))
    model: Mapped[str] = mapped_column(String(64))
    attempt: Mapped[int] = mapped_column(Integer)
    input_tokens: Mapped[int] = mapped_column(Integer)
    output_tokens: Mapped[int] = mapped_column(Integer)
    cost_usd: Mapped[float | None] = mapped_column(Float)
    ok: Mapped[bool] = mapped_column(Boolean)
    problems: Mapped[str | None] = mapped_column(Text)  # JSON list, first 5 problems


class OddsApiUsage(Base):
    """One row per The Odds API call (ingest/odds_api.py): the x-requests-* headers."""

    __tablename__ = "odds_api_usage"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(UTCDateTime, index=True)
    endpoint: Mapped[str] = mapped_column(String(16))  # events | odds
    sport: Mapped[str] = mapped_column(String(64))
    status: Mapped[int] = mapped_column(Integer)
    remaining: Mapped[int | None] = mapped_column(Integer)
    used: Mapped[int | None] = mapped_column(Integer)
    last: Mapped[int | None] = mapped_column(Integer)  # credits this call cost


class JobState(Base):
    """Small key/value run state: team-news preview hashes, page-fetch dates, last runs."""

    __tablename__ = "job_state"

    key: Mapped[str] = mapped_column(String(255), primary_key=True)
    value: Mapped[str] = mapped_column(Text)  # JSON
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow)
