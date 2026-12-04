"""Shared Streamlit pieces: the read-only database engine, cached reads, formatting, footer."""

from __future__ import annotations

import os
from datetime import UTC, datetime

import altair as alt
import pandas as pd
import streamlit as st
from sqlalchemy import Engine, create_engine

import webchrome
import webdata
import webhtml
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
        webchrome.stop()
    url = normalize_database_url(url)
    if url.startswith("postgresql+psycopg"):
        eng = create_engine(url, pool_size=2, max_overflow=2, pool_pre_ping=True,
                            pool_recycle=300,
                            connect_args={"prepare_threshold": None, "connect_timeout": 10})
        return eng.execution_options(postgresql_readonly=True)
    return create_engine(url)


# --- My bets: the one table the site writes, through its own role (docs/site.md) -----------
# Local preview only (never on Community Cloud, where both come from the app's secrets):
LOCAL_BETS_URL_ENV = "ODDSMAKER_SITE_BETS_URL"
LOCAL_BETS_PASSPHRASE_ENV = "ODDSMAKER_SITE_BETS_PASSPHRASE"


def _secret(section: str, key: str) -> str | None:
    try:
        return st.secrets[section][key] or None
    except (KeyError, FileNotFoundError, st.errors.StreamlitSecretNotFoundError):
        return None


@st.cache_resource
def bets_engine() -> Engine | None:
    """The engine of the bets_writer role (`[bets_database] url`), which can read and write
    only my_bets; None when not configured. Unlike engine(), its transactions may write."""
    url = _secret("bets_database", "url") or os.environ.get(LOCAL_BETS_URL_ENV)
    if not url:
        return None
    try:
        url = normalize_database_url(url)
        if url.startswith("postgresql+psycopg"):
            return create_engine(url, pool_size=1, max_overflow=1, pool_pre_ping=True,
                                 pool_recycle=300,
                                 connect_args={"prepare_threshold": None,
                                               "connect_timeout": 10})
        return create_engine(url)
    except Exception as exc:  # a malformed URL: report the kind only, never the URL text
        raise RuntimeError(f"bad [bets_database] url ({type(exc).__name__})") from None


MIN_PASSPHRASE = 16  # shorter passphrases are refused: the page is reachable by every viewer


def bets_passphrase() -> str | None:
    """The passphrase that unlocks logging, editing and deleting bets (`[bets] passphrase`);
    None when missing or shorter than MIN_PASSPHRASE characters (the page then says so)."""
    p = _secret("bets", "passphrase") or os.environ.get(LOCAL_BETS_PASSPHRASE_ENV)
    return p if p and len(p) >= MIN_PASSPHRASE else None


@st.cache_data(ttl=CACHE_TTL, show_spinner="Loading your bets...")
def bet_context(match_ids: tuple[int, ...]) -> webdata.BetContext:
    return webdata.load_bet_context(engine(), match_ids)


@st.cache_data(ttl=CACHE_TTL, show_spinner=False)
def bet_choices(include: tuple[int, ...]) -> pd.DataFrame:
    return webdata.load_bet_choices(engine(), datetime.now(UTC), include)


@st.cache_data(ttl=3600)
def devig_method() -> str:
    return str(load_pricing_params().devig)


@st.cache_data(ttl=CACHE_TTL, show_spinner="Loading prices...")
def board() -> webdata.Board:
    return webdata.load_board(engine(), datetime.now(UTC))


@st.cache_data(ttl=CACHE_TTL, show_spinner="Loading the track record...")
def track_record(rules: str | None = None, since: datetime | None = None) -> webdata.TrackRecord:
    """Live picks under one pricing rules version (None: all) made since ``since`` (default:
    the first freeze)."""
    return webdata.load_track_record(engine(), since or webdata.FREEZE, rules)


@st.cache_data(ttl=CACHE_TTL, show_spinner="Loading past value bets...")
def pick_history() -> pd.DataFrame:
    return webdata.load_pick_history(engine())


@st.cache_data(ttl=3600, show_spinner="Ranking the sportsbooks...")
def book_ranking() -> pd.DataFrame:
    return webdata.load_book_ranking(engine(), datetime.now(UTC))


def cost_text(v: float | None) -> str:
    """'$4.80' (an expected cost per $100) or 'gain $1.20' (an expected gain)."""
    if v is None or pd.isna(v):
        return "–"
    if round(v, 2) == 0:
        return "$0.00"
    return f"${v:,.2f}" if v > 0 else f"gain ${-v:,.2f}"


@st.cache_data(ttl=3600)
def min_ev() -> float:
    return float(load_pricing_params().min_ev)


def day(d) -> str:
    """'4 Dec 2026' (no leading zero)."""
    return f"{d.day} {d:%b %Y}"


def rules_change_note() -> str | None:
    """One line on the latest change of the value-bet threshold (rules versions in
    config/pricing.yaml), or None while there has only been one version."""
    periods = webdata.rules_periods()
    if len(periods) < 2:
        return None
    old, new = periods[-2], periods[-1]
    return (f"The value-bet threshold changed from {old.min_ev:.0%} to {new.min_ev:.0%} on "
            f"{day(new.frozen_at)}. Smaller edges are less certain: a {new.min_ev:.0%} edge is "
            "close to the error in our own fair odds, so more of these bets will be noise.")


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


esc = webhtml.esc  # database text shown literally inside our HTML snippets
link = webhtml.link  # an escaped source link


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
    """'Pinnacle' / 'Kalshi'; 'sharp' when the source is missing (read as "a sharp price")."""
    if source is None or (not isinstance(source, str) and pd.isna(source)) or not source:
        return "sharp"
    return {"odds_api:pinnacle": "Pinnacle", "kalshi:kalshi": "Kalshi"}.get(source, source)


def league_name(code: str) -> str:
    lg = LEAGUES.get(code)
    return lg.name if lg else code


# --- page chrome: styles, header, charts, footer ---------------------------------------------

ODDS_KEY = "odds_fmt"
FORMATS = ("American", "Decimal")


styles = webchrome.styles  # the entry point draws these; kept here for pages


def fmt() -> str:
    """The odds format picked in the page header (one setting for every page)."""
    return st.session_state.get(ODDS_KEY) or "American"


def updated_text() -> str:
    b = board()
    t = webdata.last_update(b)
    if t is None:
        return "no data yet"
    return f"{pd.Timestamp(t):%a %d %b, %H:%M} UTC ({age(t, b.now)})"


def header(title: str, intro: str | None = None) -> None:
    """Page title and intro on the left; odds format and the 'updated' line on the right."""
    left, right = st.columns([3, 1.3], vertical_alignment="bottom")
    with left:
        st.html(webhtml.masthead(title, intro))
    with right:
        controls()


def controls(updated: bool = True) -> None:
    """The odds-format toggle and (unless `updated` is False) the 'Updated' line."""
    with st.container(key="of_controls", gap="small"):
        # keep the choice when the page changes (the widget's own state is dropped off-page)
        st.session_state[ODDS_KEY] = st.session_state.get(ODDS_KEY) or FORMATS[0]
        st.segmented_control("Odds format", FORMATS, key=ODDS_KEY)
        if not updated:
            return
        b = board()
        t = webdata.last_update(b)
        short = f"Updated {age(t, b.now)}" if t is not None else "No prices yet"
        st.html(f'<div class="of-note of-updated" title="Prices updated {esc(updated_text())}">'
                f"{esc(short)}</div>")


def section(title: str, help_text: str | None = None) -> None:
    tip = f' title="{esc(help_text)}"' if help_text else ""
    st.html(f'<div class="of-section"{tip}>{esc(title)}</div>')


# One chart style for the whole site: 2px round lines, ringed dots, rounded bar ends,
# horizontal hairline grid, no frame, Inter labels, dark tooltips (site.css).
GRID = "#26303B"
AXIS_TEXT = "#9AA4B2"  # 7.6:1 on the page, 6.9:1 on a card
ACCENT = "#C6F432"  # "our fair odds" line only
LOSS = "#FF6B6B"  # losses, negative edge / CLV


@alt.theme.register("oddsmaker", enable=True)
def chart_theme() -> alt.theme.ThemeConfig:
    font = "Inter, system-ui, sans-serif"
    axis = {"labelColor": AXIS_TEXT, "titleColor": AXIS_TEXT, "labelFont": font,
            "titleFont": font, "labelFontSize": 12, "titleFontSize": 12, "titleFontWeight": 500,
            "gridColor": GRID, "gridWidth": 1, "domain": False, "tickColor": GRID,
            "tickSize": 4, "labelPadding": 6, "titlePadding": 12}
    return {"config": {
        "background": "transparent",
        "view": {"stroke": None},
        "font": font,
        "axis": axis,
        "legend": {"labelColor": "#C9D1DB", "titleColor": AXIS_TEXT, "labelFont": font,
                   "titleFont": font, "labelFontSize": 12, "titleFontSize": 12,
                   "orient": "bottom", "direction": "horizontal", "columns": 3,
                   "symbolStrokeWidth": 1.5, "rowPadding": 6, "columnPadding": 16},
        # horizontal hairlines only; a chart turns on its x grid where it helps (bar charts)
        "axisX": {"grid": False},
        "axisY": {"grid": True},
        "line": {"strokeWidth": 2, "strokeCap": "round", "strokeJoin": "round"},
        "point": {"size": 64, "filled": True},
        # dots carry a ring in the page color, so they stay legible where they overlap
        "circle": {"size": 64, "stroke": "#0B0F14", "strokeWidth": 1.5},
        "bar": {"cornerRadiusEnd": 4},
        "rule": {"strokeCap": "round"},
    }}


def fade(color: str, strength: float = 0.35, down: bool = True) -> alt.Gradient:
    """The site's signature fill: ``color`` fading to clear. ``down``: strongest at the top of
    the mark (an area above zero); otherwise strongest at its bottom (an area below zero)."""
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    stops = [alt.GradientStop(color=f"rgba({r},{g},{b},{strength})", offset=0),
             alt.GradientStop(color=f"rgba({r},{g},{b},0)", offset=1)]
    return alt.Gradient(gradient="linear", stops=stops, x1=1, x2=1,
                        y1=0 if down else 1, y2=1 if down else 0)


def ramp(color: str, start: float = 0.3, toward_right: bool = True) -> alt.Gradient:
    """A horizontal gradient for a bar: faint at zero, solid at the bar's tip (to the right for
    a positive bar, to the left for a negative one)."""
    r, g, b = (int(color[i:i + 2], 16) for i in (1, 3, 5))
    stops = [alt.GradientStop(color=f"rgba({r},{g},{b},{start})", offset=0),
             alt.GradientStop(color=f"rgba({r},{g},{b},1)", offset=1)]
    return alt.Gradient(gradient="linear", stops=stops, y1=0, y2=0,
                        x1=0 if toward_right else 1, x2=1 if toward_right else 0)


def chart(c) -> None:
    """Every chart goes through here, with the site theme (not Streamlit's)."""
    st.altair_chart(c, width="stretch", theme=None)


footer = webchrome.footer


# --- tables: one style for every table on the site --------------------------------------------
# Cells hold real numbers (so a column sorts as numbers) and the column kind sets the format.
# Color carries meaning only: losses and negative numbers red, wins lime, pending / void grey.

ODDS, PCT, MONEY, SIGNED_MONEY, COUNT, RESULT, COST = (
    "odds", "pct", "money", "signed_money", "count", "result", "cost")
RESULT_COLORS = {"win": ACCENT, "loss": LOSS, "pending": AXIS_TEXT, "void": AXIS_TEXT}
ROW_HEIGHT = 38  # px; Streamlit's default is 35


def odds_value(decimal: float | None, fmt: str) -> float | None:
    """A decimal price as the number shown: American (e.g. 130, -109) or decimal."""
    if decimal is None or pd.isna(decimal) or decimal <= 1:
        return None
    if fmt == "American":
        return float(round(decimal_to_american(decimal)))
    return float(decimal)


def pct_value(x: float | None) -> float | None:
    """A fraction as the percent shown (0.089 -> 8.9)."""
    return None if x is None or pd.isna(x) else round(float(x) * 100, 1)


NUMERIC = (ODDS, PCT, MONEY, SIGNED_MONEY, COUNT, COST)


def _formatter(kind: str | None, fmt: str):
    """How a number of this kind is shown; None for text columns."""
    if kind == ODDS:
        return (lambda v: f"{v:+.0f}") if fmt == "American" else (lambda v: f"{v:.2f}")
    if kind == PCT:
        return lambda v: ("0.0%" if round(v, 1) == 0
                          else f"{'+' if v > 0 else '−'}{abs(v):.1f}%")
    if kind == MONEY:
        return lambda v: f"${v:,.2f}"
    if kind == SIGNED_MONEY:
        return lambda v: ("$0.00" if round(v, 2) == 0
                          else f"{'+' if v > 0 else '−'}${abs(v):,.2f}")
    if kind == COUNT:
        return lambda v: f"{v:.0f}"
    if kind == COST:
        return cost_text
    return None


def _cell_color(kind: str | None, v) -> str:
    """``v``: the cell's number (or its text for a RESULT column)."""
    if kind == RESULT:
        c = RESULT_COLORS.get(str(v))
        return f"color: {c}" if c else ""
    if kind in (PCT, SIGNED_MONEY) and v is not None and pd.notna(v) and v < 0:
        return f"color: {LOSS}"
    if kind == COST and v is not None and pd.notna(v) and v < 0:  # an expected gain
        return f"color: {ACCENT}"
    return ""


def table(df: pd.DataFrame, kinds: dict[str, str], fmt: str = "American",
          help: dict[str, str] | None = None, pinned: str | None = None,
          lowest: tuple[str, ...] = (), **kwargs):
    """Every table on the site goes through here. ``kinds``: column -> ODDS | PCT | MONEY |
    SIGNED_MONEY | COUNT | RESULT (other columns are text); ``help``: column tooltips;
    ``pinned``: a first column kept in view when scrolling sideways; ``lowest``: columns whose
    lowest number is marked (bold, lime: e.g. the cheapest book). Other keyword arguments
    go to st.dataframe (key, on_select, ...); returns what it returns.

    A number column without gaps keeps its numbers (it sorts as numbers; the styler only sets
    how they read). Streamlit draws a missing number as "None" whatever the styler says, so a
    column with gaps is shown as formatted text with '–' in them, right-aligned."""
    help = help or {}
    numbers = {c: pd.to_numeric(df[c], errors="coerce").astype(float)
               for c, k in kinds.items() if k in NUMERIC and c in df}
    shown = df.copy()
    config = {}
    for c in df.columns:
        kind, tip = kinds.get(c), help.get(c)
        if c in numbers and numbers[c].isna().any():
            f = _formatter(kind, fmt)
            shown[c] = [f(v) if pd.notna(v) else "–" for v in numbers[c]]
            config[c] = st.column_config.TextColumn(c, help=tip, alignment="right")
        elif c in numbers:
            shown[c] = numbers[c]
            config[c] = st.column_config.NumberColumn(c, help=tip)
        else:
            config[c] = st.column_config.Column(c, help=tip)
    if pinned:
        config[pinned] = st.column_config.Column(pinned, help=help.get(pinned), pinned=True)
    styled = shown.style
    for c in df.columns:
        kind = kinds.get(c)
        if c in numbers and not numbers[c].isna().any():
            styled = styled.format(_formatter(kind, fmt), subset=[c])
        if kind in (PCT, SIGNED_MONEY, RESULT, COST) or c in lowest:
            # color from the number (or the result text), whichever way the cell is shown
            values = numbers[c] if c in numbers else df[c]
            colors = [_cell_color(kind, v) for v in values]
            if c in lowest and c in numbers and numbers[c].notna().any():
                low = numbers[c].min()
                colors = [f"color: {ACCENT}; font-weight: 700" if pd.notna(v) and v == low
                          else col for v, col in zip(numbers[c], colors, strict=True)]
            styled = styled.apply(lambda _col, cs=colors: cs, subset=[c])
    return st.dataframe(styled, column_config=config, hide_index=True, width="stretch",
                        row_height=ROW_HEIGHT, **kwargs)
