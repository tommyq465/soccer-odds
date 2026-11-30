"""Run every page of the site from the committed code, with only app/requirements.txt installed.

CI (.github/workflows/ci.yml, job "site") runs this on a fresh runner: checkout, then
`pip install -r app/requirements.txt` (exactly what Streamlit Community Cloud installs, and not
the oddsmaker package itself), then `python app/check_pages.py`. It catches a page that imports
something the commit lacks (a missing file or name, or a dependency that is only in
pyproject.toml) before the push reaches the live site.

Each page runs in Streamlit's AppTest against an empty SQLite database in a temporary folder,
with explicit secrets (the real .streamlit/secrets.toml is never read). Prints one line per page
and exits 1 if any page fails. Safe to run locally too.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
APP = ROOT / "app"
sys.path[:0] = [str(ROOT / "src"), str(APP)]

from streamlit.testing.v1 import AppTest  # noqa: E402

import oddsmaker  # noqa: E402
import webchrome  # noqa: E402
from oddsmaker.db.schema import create_all  # noqa: E402
from oddsmaker.db.session import get_engine  # noqa: E402

PASSPHRASE = "check-pages-passphrase"  # a throwaway value for this temporary database only


def page_problems(at: AppTest) -> list[str]:
    out = [f"exception: {e.value}" for e in at.exception]
    if any(webchrome.PAGE_FAILED in e.value for e in at.error):
        out.append("the page failed to load (traceback above)")
    html = " ".join(str(h.proto.body) for h in at.get("html"))
    if "1-800-GAMBLER" not in html:
        out.append("no footer")
    return out


def main() -> int:
    if not Path(oddsmaker.__file__).resolve().is_relative_to(ROOT / "src"):
        print(f"FAIL: oddsmaker is imported from {oddsmaker.__file__}, not this checkout")
        return 1
    views = sorted((APP / "views").glob("*.py"))
    failed = 0
    # ignore_cleanup_errors: on Windows the engines may still hold the file open
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
        url = f"sqlite:///{(Path(tmp) / 'site.db').as_posix()}"
        create_all(get_engine(url))
        at = AppTest.from_file(str(APP / "streamlit_app.py"), default_timeout=120)
        at.secrets["database"] = {"url": url}
        at.secrets["bets_database"] = {"url": url}
        at.secrets["bets"] = {"passphrase": PASSPHRASE}
        at.run()
        for view in views:
            at.switch_page(f"views/{view.name}").run()
            problems = page_problems(at)
            if view.name == "my_bets.py" and not problems:  # unlock: run the rest of the page
                at.text_input[0].input(PASSPHRASE)
                at.button[0].click().run()
                problems = page_problems(at)
                if any(t.label == "Passphrase" for t in at.text_input):
                    problems.append("the passphrase did not unlock the page")
            failed += bool(problems)
            print(f"{'FAIL' if problems else 'ok'}: {view.name}"
                  + (f" ({'; '.join(problems)})" if problems else ""))
    print("PASS" if not failed else f"FAIL: {failed} page(s)")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
