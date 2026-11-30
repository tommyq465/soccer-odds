"""Shared test setup."""

import sys

import pytest


@pytest.fixture(autouse=True)
def _not_on_actions(monkeypatch):
    """Tests run the same on a GitHub runner as locally. GitHub sets GITHUB_ACTIONS=true on every
    runner (a workflow can't unset it), which makes require_production_db refuse the tests'
    SQLite databases; the test of that refusal sets the variable itself."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)


@pytest.fixture(autouse=True)
def _fresh_streamlit_caches():
    """st.cache_resource / st.cache_data live for the whole process, so without this an AppTest
    would reuse the database engine (and cached reads) of an earlier test's database."""
    st = sys.modules.get("streamlit")
    if st is not None:
        st.cache_resource.clear()
        st.cache_data.clear()
