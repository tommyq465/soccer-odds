"""Soccer fair-odds website (Phase 7). Run: streamlit run app/streamlit_app.py

Reads only our database (CLAUDE.md), through a read-only role; no external API calls. The
database URL comes from Streamlit secrets (`[database] url`); docs/site.md has the setup.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

APP_DIR = Path(__file__).resolve().parent
ROOT = APP_DIR.parent
for p in (APP_DIR, ROOT / "src"):  # the oddsmaker package is imported from the checkout
    if str(p) not in sys.path:
        sys.path.insert(0, str(p))
os.environ.setdefault("ODDSMAKER_HOME", str(ROOT))  # config/ is read from this checkout

import streamlit as st  # noqa: E402

import webui  # noqa: E402

st.set_page_config(page_title="Soccer Fair Odds", page_icon=":material/sports_soccer:",
                   layout="wide", initial_sidebar_state="collapsed")

pages = [
    st.Page(APP_DIR / "views" / "home.py", title="Home", icon=":material/home:", default=True),
    st.Page(APP_DIR / "views" / "value_bets.py", title="Value bets", icon=":material/paid:"),
    st.Page(APP_DIR / "views" / "matches.py", title="Matches", icon=":material/sports_soccer:"),
    st.Page(APP_DIR / "views" / "track_record.py", title="Track record",
            icon=":material/monitoring:"),
    st.Page(APP_DIR / "views" / "how_it_works.py", title="How it works",
            icon=":material/help:"),
]
# Page links in Streamlit's top bar (a menu on phones); each page's header holds the odds toggle
page = st.navigation(pages, position="top")
webui.styles()
page.run()
webui.footer()
