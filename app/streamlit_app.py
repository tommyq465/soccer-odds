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

# Streamlit keeps imported modules in memory, and its file watcher only notices changes while a
# browser session is open. A deploy that updates the checkout with nobody viewing (Community
# Cloud after a push) would leave old copies of our modules running against new page scripts
# (2026-11-30: AttributeError webhtml.hero). So on every run, if any of our own modules changed
# on disk since it was imported, import all of them fresh (together: they import each other).
OWN_MODULES = ("webhtml", "webdata", "webui", "betstore")
# read before importing, so an edit landing during the import is still seen as newer next run
_mtimes = {n: os.path.getmtime(APP_DIR / f"{n}.py") for n in OWN_MODULES}
if any(n in sys.modules and getattr(sys.modules[n], "_loaded_mtime", None) != _mtimes[n]
       for n in OWN_MODULES):
    for n in OWN_MODULES:
        sys.modules.pop(n, None)

import betstore  # noqa: E402, F401  (My bets page; listed so it reloads too)
import webui  # noqa: E402

for _n in OWN_MODULES:
    _m = sys.modules[_n]
    if not hasattr(_m, "_loaded_mtime"):
        _m._loaded_mtime = _mtimes[_n]

st.set_page_config(page_title="Soccer Fair Odds", page_icon=":material/sports_soccer:",
                   layout="wide", initial_sidebar_state="collapsed")

pages = [
    st.Page(APP_DIR / "views" / "home.py", title="Home", icon=":material/home:", default=True),
    st.Page(APP_DIR / "views" / "value_bets.py", title="Value bets", icon=":material/paid:"),
    st.Page(APP_DIR / "views" / "matches.py", title="Matches", icon=":material/sports_soccer:"),
    st.Page(APP_DIR / "views" / "track_record.py", title="Track record",
            icon=":material/monitoring:"),
    st.Page(APP_DIR / "views" / "my_bets.py", title="My bets", icon=":material/receipt_long:"),
    st.Page(APP_DIR / "views" / "how_it_works.py", title="How it works",
            icon=":material/help:"),
]
# Page links in Streamlit's top bar (a menu on phones); each page's header holds the odds toggle
page = st.navigation(pages, position="top")
webui.styles()
page.run()
webui.footer()
