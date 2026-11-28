"""Shared Streamlit pieces: the read-only database engine, cached reads, formatting, footer."""

from __future__ import annotations

import os
from datetime import UTC, datetime

import pandas as pd
import streamlit as st
from sqlalchemy import Engine, create_engine

import webdata
from oddsmaker.config import LEAGUES, normalize_database_url
from oddsmaker.pricing.odds import decimal_to_american, format_american
from oddsmaker.pricing.params import load_pricing_params

CACHE_TTL = 300  # seconds: database reads are cached for 5 minutes
# For a local preview without a secrets file (e.g. the local SQLite copy). Never a credential
# in the repo: on Streamlit Community Cloud the URL comes from the app's secrets.
LOCAL_URL_ENV = "ODDSMAKER_SITE_DATABASE_URL"


def _database_url() -> str | None:
    try:
        url = st.secrets["database"]["url"]
    except (KeyError, FileNotFoundError, st.errors.StreamlitSecretNotFoundError):
        url = None
    return url or os.environ.get(LOCAL_URL_ENV)


@st.cache_resource
def engine() -> Engine:
    """One pooled engine per server process. Postgres: psycopg 3 without prepared statements
    (Supabase's transaction pooler) and every transaction READ ONLY, on top of the read-only
    database role, so the site cannot write even by mistake."""
    url = _database_url()
    if not url:
        st.error("The database is not configured (no `[database] url` in Streamlit secrets).")
        st.stop()
    url = normalize_database_url(url)
    if url.startswith("postgresql+psycopg"):
        eng = create_engine(url, pool_size=2, max_overflow=2, pool_pre_ping=True,
                            pool_recycle=300,
                            connect_args={"prepare_threshold": None, "connect_timeout": 10})
        return eng.execution_options(postgresql_readonly=True)
    return create_engine(url)


@st.cache_data(ttl=CACHE_TTL, show_spinner="Loading prices...")
def board() -> webdata.Board:
    return webdata.load_board(engine(), datetime.now(UTC))


@st.cache_data(ttl=CACHE_TTL, show_spinner="Loading the track record...")
def track_record() -> webdata.TrackRecord:
    return webdata.load_track_record(engine())


@st.cache_data(ttl=3600)
def min_ev() -> float:
    return float(load_pricing_params().min_ev)


@st.cache_data(ttl=3600)
def credits() -> dict:
    return webdata.load_credits()


# --- formatting ------------------------------------------------------------------------------

def odds(decimal: float | None, fmt: str) -> str:
    if decimal is None or pd.isna(decimal) or decimal <= 1:
        return "–"
    if fmt == "American":
        return format_american(decimal_to_american(decimal))
    return f"{decimal:.2f}"


def pct(x: float | None, signed: bool = True) -> str:
    if x is None or pd.isna(x):
        return "–"
    return f"{x * 100:+.1f}%" if signed else f"{x * 100:.1f}%"


def md(text) -> str:
    """Database text (player names, reasons, agent sentences) shown literally in markdown."""
    if text is None:
        return ""
    out = str(text)
    for ch in "\\`*_[]()<>#|~$:":  # backslash first
        out = out.replace(ch, "\\" + ch)
    return out


def kickoff(ts) -> str:
    return f"{pd.Timestamp(ts):%a %d %b, %H:%M} UTC"


def age(ts, now: datetime) -> str:
    """'as of' text: '35 min ago', '3 h ago', '2 days ago'."""
    if ts is None or pd.isna(ts):
        return "unknown"
    mins = (pd.Timestamp(now) - pd.Timestamp(ts)).total_seconds() / 60
    if mins < 90:
        return f"{max(mins, 0):.0f} min ago"
    if mins < 48 * 60:
        return f"{mins / 60:.0f} h ago"
    return f"{mins / 1440:.0f} days ago"


def sharp_label(source: str | None) -> str:
    return {"odds_api:pinnacle": "Pinnacle", "kalshi:kalshi": "Kalshi"}.get(
        source or "", source or "sharp price")


def league_name(code: str) -> str:
    lg = LEAGUES.get(code)
    return lg.name if lg else code


def odds_format_toggle(key: str = "odds_fmt") -> str:
    return st.segmented_control("Odds format", ["American", "Decimal"], default="American",
                                key=key) or "American"


def footer() -> None:
    st.divider()
    st.caption("21+ · Gambling problem? Call 1-800-GAMBLER · For information only, not betting "
               "advice.")
    st.caption("Football data provided by the "
               "[Football-Data.org API](https://www.football-data.org/).")
