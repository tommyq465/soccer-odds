"""Shared test setup."""

import pytest


@pytest.fixture(autouse=True)
def _not_on_actions(monkeypatch):
    """Tests run the same on a GitHub runner as locally. GitHub sets GITHUB_ACTIONS=true on every
    runner (a workflow can't unset it), which makes require_production_db refuse the tests'
    SQLite databases; the test of that refusal sets the variable itself."""
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
