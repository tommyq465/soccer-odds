"""Shared Streamlit pieces: the read-only database engine, cached reads, formatting, footer."""

from __future__ import annotations

import html
import os
from datetime import UTC, datetime

import pandas as pd
import streamlit as st
from sqlalchemy import Engine, create_engine

import webdata
from oddsmaker.config import LEAGUES, normalize_database_url
from oddsmaker.pricing.odds import decimal_to_american, format_american
from oddsmaker.pricing.params import load_pricing_params

# Black, grey and white palette (theme in .streamlit/config.toml). Tags must read without color:
# a value tag is a filled white badge in bold black, a held tag an outlined grey badge.
_BADGE = ("display:inline-block;border-radius:0.5rem;padding:0 0.45rem;font-size:0.85em;"
          "line-height:1.5;white-space:nowrap;")
BADGE_STYLES = {
    "value": _BADGE + "background:#FFFFFF;color:#000000;font-weight:700;"
                      "border:1.5px solid #FFFFFF;",
    "held": _BADGE + "background:transparent;color:#D4D4D4;font-weight:400;"
                     "border:1.5px solid #A3A3A3;",
}


def badge(text: str, kind: str) -> str:
    """Inline HTML badge (render with unsafe_allow_html=True); the text is escaped."""
    return f'<span style="{BADGE_STYLES[kind]}">{html.escape(text)}</span>'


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
    # Not st.caption (60% opacity): the responsible-gambling line stays at full contrast,
    # #BDBDBD on #0E0E0E is 10.3:1, and the underlined link is white.
    st.markdown(
        '<div style="color:#BDBDBD;font-size:0.875rem;line-height:1.6">'
        "21+ · Gambling problem? Call 1-800-GAMBLER · For information only, not betting advice."
        "<br>Football data provided by the "
        '<a href="https://www.football-data.org/" style="color:#FFFFFF;text-decoration:underline">'
        "Football-Data.org API</a>.</div>", unsafe_allow_html=True)
