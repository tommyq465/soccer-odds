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
    """'+4.1%' / '-8.6%' (one decimal); an edge that rounds to zero shows as '0.0%'."""
    if x is None or pd.isna(x):
        return "–"
    if round(x * 100, 1) == 0:
        return "0.0%"
    return f"{x * 100:+.1f}%" if signed else f"{x * 100:.1f}%"


def md(text) -> str:
    """Database text (player names, reasons, agent sentences) shown literally in markdown."""
    if text is None:
        return ""
    out = str(text)
    for ch in "\\`*_[]()<>#|~$:":  # backslash first
        out = out.replace(ch, "\\" + ch)
    return out


def esc(text) -> str:
    """Database text shown literally inside our HTML snippets."""
    return html.escape("" if text is None else str(text))


def link(name: str, url: str | None) -> str:
    """An escaped HTML source link (plain name when there is no URL)."""
    if not url:
        return esc(name)
    return f'<a href="{esc(url)}" target="_blank" rel="noopener">{esc(name)}</a>'


def kickoff(ts) -> str:
    return f"{pd.Timestamp(ts):%a %d %b · %H:%M} UTC"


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


# --- page chrome: styles, sidebar, footer ----------------------------------------------------

ODDS_KEY = "odds_fmt"
FORMATS = ("American", "Decimal")

# Shared styles for our HTML snippets (match cards, labeled lines, metric grid, footer). Same
# black/grey/white palette as .streamlit/config.toml; small text stays at #BDBDBD or brighter
# (10.3:1 on #0E0E0E), so nothing important is faded.
CSS = """
<style>
.of-head {display:flex; flex-wrap:wrap; justify-content:space-between; align-items:baseline;
  gap:0.1rem 1rem; margin-bottom:0.35rem;}
.of-head .teams {font-size:1.15rem; font-weight:700; color:#FFFFFF;}
.of-head .when, .of-meta {color:#BDBDBD; font-size:0.875rem;}
.of-meta {margin:-0.2rem 0 0.4rem 0;}
table.of-odds {width:100%; max-width:48rem; border-collapse:collapse; border:none !important;
  font-size:0.95rem; margin:0 0 0.75rem 0;}
table.of-odds th, table.of-odds td {border:none !important; background:transparent !important;
  text-align:left; padding:0.3rem 1rem 0.3rem 0;}
table.of-odds th {color:#BDBDBD; font-weight:600; font-size:0.8rem;
  border-bottom:1px solid #404040 !important;}
table.of-odds td {border-bottom:1px solid #262626 !important; vertical-align:top;}
table.of-odds tr:last-child td {border-bottom:none !important;}
table.of-odds .num {font-variant-numeric:tabular-nums; white-space:nowrap;}
table.of-odds th[title] {text-decoration:underline dotted; cursor:help;}
.of-lines {display:grid; grid-template-columns:max-content 1fr; gap:0.3rem 1rem;
  font-size:0.925rem; line-height:1.45; margin-bottom:0.5rem;}
.of-lines .lbl {color:#BDBDBD; font-weight:600; white-space:nowrap;}
.of-lines .lbl[title] {text-decoration:underline dotted; cursor:help;}
.of-src {color:#BDBDBD;}
.of-src a, .of-foot a {color:#FFFFFF; text-decoration:underline;}
.of-metrics {display:grid; grid-template-columns:repeat(auto-fit, minmax(9rem, 1fr));
  gap:0.75rem; margin:0.25rem 0 0.5rem 0;}
.of-metric {background:#1A1A1A; border:1px solid #404040; border-radius:0.5rem;
  padding:0.6rem 0.8rem;}
.of-metric .k {color:#BDBDBD; font-size:0.8rem;}
.of-metric .k[title] {text-decoration:underline dotted; cursor:help;}
.of-metric .v {color:#FFFFFF; font-size:1.5rem; font-weight:700;
  font-variant-numeric:tabular-nums;}
.of-brand {font-size:1.2rem; font-weight:700; color:#FFFFFF; margin:0 0 0.25rem 0;}
.of-updated {color:#BDBDBD; font-size:0.8rem;}
.of-foot {color:#BDBDBD; font-size:0.8rem; line-height:1.6; margin-top:2.5rem;}
@media (max-width: 640px) {
  .of-lines {grid-template-columns:1fr; gap:0 0;}
  .of-lines .val {margin-bottom:0.35rem;}
  table.of-odds {font-size:0.875rem;}
  table.of-odds th, table.of-odds td {padding-right:0.5rem;}
}
</style>
"""


def styles() -> None:
    st.html(CSS)


def fmt() -> str:
    """The odds format picked in the sidebar (one setting for every page)."""
    return st.session_state.get(ODDS_KEY) or "American"


def sidebar(pages: list) -> None:
    """Site name, page links, the odds-format toggle and one 'updated' line."""
    with st.sidebar:
        st.html('<div class="of-brand">Soccer Fair Odds</div>')
        for pg in pages:
            st.page_link(pg)
        st.segmented_control("Odds format", FORMATS, default=FORMATS[0], key=ODDS_KEY)
        b = board()
        t = webdata.last_update(b)
        when = (f"{pd.Timestamp(t):%a %d %b, %H:%M} UTC ({age(t, b.now)})"
                if t is not None else "no data yet")
        st.html(f'<div class="of-updated">Prices updated {when}</div>')


def footer() -> None:
    # One line (wraps on narrow screens). Not st.caption (60% opacity): the responsible-gambling
    # text stays at full contrast, #BDBDBD on #0E0E0E is 10.3:1, and the link is white.
    st.markdown(
        '<div class="of-foot">'
        "21+ · Gambling problem? Call 1-800-GAMBLER · For information only, not betting advice "
        "· Football data provided by the "
        '<a href="https://www.football-data.org/">Football-Data.org API</a>.</div>',
        unsafe_allow_html=True)
