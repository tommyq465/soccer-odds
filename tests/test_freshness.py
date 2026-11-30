"""The site's reload guard (app/freshness.py) and page isolation (app/streamlit_app.py)."""

from __future__ import annotations

import importlib
import os
import sys
import types
from pathlib import Path

import pytest

import freshness
from check_pages import page_problems
from oddsmaker.db.schema import create_all
from oddsmaker.db.session import get_engine

APP = Path(__file__).resolve().parents[1] / "app"
SRC = Path(__file__).resolve().parents[1] / "src"


@pytest.fixture
def fresh_state(monkeypatch):
    """Each test starts with no recorded fingerprint and leaves the real one alone."""
    monkeypatch.delattr(sys, freshness._STATE_ATTR, raising=False)


def test_refresh_drops_changed_modules_and_keeps_others(tmp_path, monkeypatch, fresh_state):
    pkg = tmp_path / "ourpkg"
    pkg.mkdir()
    (pkg / "__init__.py").write_text("")
    mod = pkg / "thing.py"
    mod.write_text("VALUE = 1\n")
    monkeypatch.syspath_prepend(str(tmp_path))
    import ourpkg.thing

    assert ourpkg.thing.VALUE == 1
    freshness.refresh([pkg])  # first call records the fingerprint (and drops what is loaded)
    import ourpkg.thing  # noqa: F811

    assert freshness.refresh([pkg]) == []  # nothing changed: nothing dropped
    assert "ourpkg.thing" in sys.modules
    mod.write_text("VALUE = 22\n")  # a deploy: different size, so a different fingerprint
    os.utime(mod, ns=(1, 1))
    dropped = freshness.refresh([pkg])
    assert "ourpkg.thing" in dropped and "ourpkg" in dropped
    assert "pytest" not in dropped and "ourpkg.thing" not in sys.modules
    importlib.invalidate_caches()
    assert importlib.import_module("ourpkg.thing").VALUE == 22
    for name in ("ourpkg", "ourpkg.thing"):
        sys.modules.pop(name, None)


def test_refresh_never_drops_the_running_script(tmp_path, monkeypatch, fresh_state):
    script = types.ModuleType("__main__")
    script.__file__ = str(tmp_path / "streamlit_app.py")
    monkeypatch.setitem(sys.modules, "__main__", script)
    (tmp_path / "streamlit_app.py").write_text("")
    freshness.refresh([tmp_path])
    assert sys.modules["__main__"] is script


def _app(tmp_path):
    from streamlit.testing.v1 import AppTest

    url = f"sqlite:///{(tmp_path / 'app.db').as_posix()}"
    create_all(get_engine(url))
    at = AppTest.from_file("../app/streamlit_app.py", default_timeout=60)
    at.secrets["database"] = {"url": url}  # explicit: never the real secrets file
    at.secrets["bets_database"] = {"url": url}
    at.secrets["bets"] = {"passphrase": "a-test-passphrase-123"}
    return at


def test_stale_oddsmaker_module_is_replaced_after_a_deploy(tmp_path, monkeypatch):
    """The 2026-11-30 outage: the server still held oddsmaker.db.models from before MyBet
    existed, and the new betstore.py failed to import MyBet. A changed file must make the site
    import the package again from disk."""
    import oddsmaker.db.models as real

    stale = types.ModuleType("oddsmaker.db.models")
    stale.__file__ = real.__file__  # loaded from src/, like the real old copy
    monkeypatch.setitem(sys.modules, "oddsmaker.db.models", stale)
    monkeypatch.setattr(sys, freshness._STATE_ATTR, ("files as they were before the push",),
                        raising=False)
    at = _app(tmp_path)
    at.run()
    at.switch_page("views/my_bets.py").run()
    assert not at.exception and not page_problems(at)
    assert hasattr(sys.modules["oddsmaker.db.models"], "MyBet")


def test_a_broken_page_does_not_take_down_the_others(tmp_path, monkeypatch):
    for env in ("ODDSMAKER_SITE_BETS_URL", "ODDSMAKER_SITE_BETS_PASSPHRASE"):
        monkeypatch.delenv(env, raising=False)
    at = _app(tmp_path)
    at.run()
    assert not page_problems(at)
    # betstore is imported only by My bets; make that import fail
    monkeypatch.setitem(sys.modules, "betstore", None)
    at.switch_page("views/my_bets.py").run()
    problems = page_problems(at)
    assert not at.exception  # contained: no Streamlit error page
    assert problems == ["the page failed to load (traceback above)"]  # message + footer
    at.switch_page("views/home.py").run()
    assert not page_problems(at)
