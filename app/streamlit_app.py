"""Soccer fair-odds website (Phase 7). Run: streamlit run app/streamlit_app.py

Reads only our database (CLAUDE.md), through a read-only role; no external API calls. The
database URL comes from Streamlit secrets (`[database] url`); docs/site.md has the setup.

This entry point only builds the navigation and the chrome (styles, footer). Each page imports
its own modules (database reads, oddsmaker) when it runs, and a page that fails shows an error
box instead of taking the other pages down.
"""

from __future__ import annotations

import logging
import os
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ROOT = APP_DIR.parent
SRC = ROOT / "src"
# Our code comes from this checkout, first on the path even if some other copy of oddsmaker is
# installed: app/requirements.txt deliberately does not install the package (docs/site.md).
for p in (SRC, APP_DIR):
    while str(p) in sys.path:
        sys.path.remove(str(p))
    sys.path.insert(0, str(p))
os.environ.setdefault("ODDSMAKER_HOME", str(ROOT))  # config/ is read from this checkout

# Streamlit keeps imported modules in memory for the life of the server, and its reloader only
# drops modules inside app/ (and only while someone is viewing). After a deploy the site kept
# running the old oddsmaker package from src/ (2026-11-30: ImportError MyBet; earlier the same
# day AttributeError webhtml.hero). freshness.refresh drops every module loaded from app/ or
# src/oddsmaker whenever any .py file there changed. It is itself re-imported on every run, so
# the guard can never be the stale part.
sys.modules.pop("freshness", None)
import freshness  # noqa: E402

freshness.refresh((APP_DIR, SRC / "oddsmaker"))

import streamlit as st  # noqa: E402

import webchrome  # noqa: E402  (Streamlit and webhtml only: no database, no oddsmaker)

log = logging.getLogger("oddsmaker.site")

st.set_page_config(page_title="Soccer Fair Odds", page_icon=":material/sports_soccer:",
                   layout="wide", initial_sidebar_state="collapsed")

VIEWS = APP_DIR / "views"
pages = [
    st.Page(VIEWS / "home.py", title="Home", icon=":material/home:", default=True),
    st.Page(VIEWS / "value_bets.py", title="Value bets", icon=":material/paid:"),
    st.Page(VIEWS / "matches.py", title="Matches", icon=":material/sports_soccer:"),
    st.Page(VIEWS / "sportsbooks.py", title="Sportsbooks", icon=":material/storefront:"),
    st.Page(VIEWS / "track_record.py", title="Track record", icon=":material/monitoring:"),
    st.Page(VIEWS / "my_bets.py", title="My bets", icon=":material/receipt_long:"),
    st.Page(VIEWS / "how_it_works.py", title="How it works", icon=":material/help:"),
]
# Page links in Streamlit's top bar (a menu on phones); each page's header holds the odds toggle
page = st.navigation(pages, position="top")
webchrome.begin_run()
webchrome.styles()
try:
    page.run()
except Exception:  # st.stop / st.rerun are BaseExceptions and pass through untouched
    # The traceback goes to the server log only (it could name the database host); visitors
    # get a plain message and can still use the other pages.
    log.exception("page %s failed", page.title)
    webchrome.page_failed()
finally:
    webchrome.footer()  # no-op when webchrome.stop() already drew it
