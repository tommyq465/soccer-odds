"""Page chrome the entry point draws around every page: the stylesheet, the footer and the
message shown when a page fails. Imports only Streamlit and webhtml (no database, no oddsmaker),
so a broken page module can never take the navigation, styles or footer down with it."""

from __future__ import annotations

import threading
from pathlib import Path

import streamlit as st

import webhtml

CSS_PATH = Path(__file__).resolve().parent / "static" / "site.css"
PAGE_FAILED = ("This page could not be loaded right now. The other pages still work; "
               "try again in a few minutes.")


def styles() -> None:
    """The one stylesheet (app/static/site.css); st.html inlines a .css file as a <style>
    block, so it costs no extra request."""
    st.html(CSS_PATH)


_run = threading.local()  # per script run (each run has its own thread): footer drawn yet?


def begin_run() -> None:
    _run.footer = False


def footer() -> None:
    """Draw the footer once per run (the entry point calls it after every page)."""
    if getattr(_run, "footer", False):
        return
    _run.footer = True
    # Full contrast (not a faded caption): #9AA4B2 on #0B0F14 is 7.6:1, the link is lime (15.0:1).
    st.html(webhtml.FOOTER)


def stop() -> None:
    """End the page early. Use this instead of st.stop(): Streamlit drops anything drawn after
    st.stop(), so the footer is drawn first."""
    footer()
    st.stop()


def page_failed() -> None:
    st.error(PAGE_FAILED, icon=":material/error:")
