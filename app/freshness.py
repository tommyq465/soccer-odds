"""Keep the running site on the code that is on disk (imported fresh by streamlit_app.py on
every run, so this file itself can never be stale).

Why: Streamlit keeps imported modules in memory for the life of the server process, and its own
reloader only drops modules inside the main script's folder (app/) and only while a browser
session is open. The oddsmaker package lives outside app/ (src/oddsmaker), so after a deploy the
server went on using the old package with the new site code: 2026-11-30, ImportError
``MyBet`` from oddsmaker.db.models, every page down.

How: a fingerprint (path, size, mtime) of every .py file under the folders we own. When it
differs from the one taken when our modules were imported, every module loaded from those
folders is dropped from ``sys.modules``, so the next import reads the files again. The check
costs one directory walk (about a hundred stat calls) per page run.
"""

from __future__ import annotations

import sys
import threading
from collections.abc import Iterable
from pathlib import Path

# Survives the purge (it lives on the sys module, not on any module of ours)
_STATE_ATTR = "_oddsmaker_site_fingerprint"
_LOCK = getattr(sys, "_oddsmaker_site_lock", None) or threading.Lock()
sys._oddsmaker_site_lock = _LOCK  # one lock for every copy of this module


def fingerprint(dirs: Iterable[Path]) -> tuple:
    """(path, size, mtime_ns) of every .py file under ``dirs``, sorted. A changed, added or
    removed file changes it."""
    out = []
    for d in dirs:
        for p in d.rglob("*.py"):
            try:
                st = p.stat()
            except OSError:  # removed while walking
                continue
            out.append((str(p), st.st_size, st.st_mtime_ns))
    return tuple(sorted(out))


def _under(path: str | None, dirs: tuple[Path, ...]) -> bool:
    if not path:
        return False
    try:
        p = Path(path).resolve()
    except OSError:
        return False
    return any(p.is_relative_to(d) for d in dirs)


def own_modules(dirs: Iterable[Path]) -> list[str]:
    """Names of the loaded modules whose file lies under ``dirs``. Never ``__main__``: while a
    page runs, Streamlit registers the running script (app/streamlit_app.py) under that name."""
    roots = tuple(Path(d).resolve() for d in dirs)
    return [name for name, mod in list(sys.modules.items())
            if name != "__main__" and _under(getattr(mod, "__file__", None), roots)]


def refresh(dirs: Iterable[Path]) -> list[str]:
    """Drop our modules from memory if any file under ``dirs`` changed since they were loaded
    (or if this process has never recorded a fingerprint). Returns the names dropped."""
    dirs = tuple(Path(d).resolve() for d in dirs)
    with _LOCK:
        now = fingerprint(dirs)
        if getattr(sys, _STATE_ATTR, None) == now:
            return []
        dropped = own_modules(dirs)
        for name in dropped:
            sys.modules.pop(name, None)
        # Record the files as they are now: the imports after this call read these versions
        # (an edit landing during those imports is seen as a change on the next run).
        setattr(sys, _STATE_ATTR, now)
        return dropped
