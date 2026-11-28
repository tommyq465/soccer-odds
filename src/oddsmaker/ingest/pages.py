"""Polite Playwright page fetcher for team-news pages (config/news_sources.yaml).

Etiquette (CLAUDE.md "Respect sites"), same rules as ingest/http.py:
- robots.txt is checked for every URL (``PoliteClient.check_robots``, our "oddsmaker" token);
- at least 3 s between page loads; our descriptive User-Agent on the browser context;
- every page is cached on disk and fetched at most once a day (``max_age`` is clamped to >= 1 day);
- a failed load falls back to a stale cache when there is one, otherwise the page is skipped;
  a failure (load error or robots disallow) is cached too, so the page is not retried for a day;
- sportsbook domains are refused outright (CLAUDE.md: never scrape sportsbooks), whatever the
  config says.

Only visible text and links are kept (``document.body.innerText`` and ``<a>`` hrefs).
Playwright is imported lazily, so tests use a fake fetcher and never start a browser.
"""

from __future__ import annotations

import hashlib
import json
import logging
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit

from oddsmaker.config import CACHE_DIR, MIN_REQUEST_INTERVAL_S, USER_AGENT
from oddsmaker.ingest.http import ONE_DAY, PoliteClient, cache_is_fresh

log = logging.getLogger(__name__)

PAGE_CACHE = CACHE_DIR / "pages"
# Substrings of hosts we never fetch (free-tier-guard list plus common US/EU books).
SPORTSBOOK_HOSTS = ("draftkings", "fanduel", "betmgm", "caesars", "williamhill", "bet365",
                    "betrivers", "fanatics", "hardrock", "espnbet", "thescore", "ballybet",
                    "pinnacle", "betfair", "betway", "unibet", "pointsbet", "bovada",
                    "betonline", "888sport", "paddypower", "skybet", "ladbrokes", "coral",
                    "betvictor", "kalshi", "polymarket")


def is_sportsbook(url: str) -> bool:
    host = (urlsplit(url).netloc or "").lower()
    return any(s in host for s in SPORTSBOOK_HOSTS)


KEEP_RESOURCES = ("document", "script", "xhr", "fetch")


def _site(host: str) -> str:
    """Last two labels, or three for .co.uk-style hosts ('www.sportsmole.co.uk' ->
    'sportsmole.co.uk')."""
    parts = host.lower().split(".")
    two_level = len(parts) >= 3 and len(parts[-1]) == 2 and parts[-2] in ("co", "com", "org", "ac")
    n = 3 if two_level else 2
    return ".".join(parts[-n:])


def _only_page_requests(route) -> None:
    """Browser requests other than the page itself are blocked: no images, fonts, styles,
    media, ads or third-party hosts (the 3 s spacing rule then covers every request we make).
    Same-site scripts and XHR stay allowed in case the page renders its text client-side."""
    req = route.request
    frame = req.frame
    page_url = frame.url if frame is not None and frame.url.startswith("http") else req.url
    same_site = _site(urlsplit(req.url).netloc) == _site(urlsplit(page_url).netloc)
    if req.resource_type in KEEP_RESOURCES and (same_site or req.is_navigation_request()):
        route.continue_()
    else:
        route.abort()


@dataclass
class PageText:
    url: str
    text: str
    links: list[dict] = field(default_factory=list)  # [{"text": ..., "href": ...}]
    fetched_at: datetime | None = None


class PlaywrightFetcher:
    """Use as a context manager: the browser starts on the first uncached fetch only."""

    def __init__(self, cache_dir: Path = PAGE_CACHE, interval: float = MIN_REQUEST_INTERVAL_S,
                 robots: PoliteClient | None = None, timeout_ms: int = 45000, state=None):
        self.cache_dir = cache_dir
        # Optional run state (db.state.DbState): when each URL was last loaded. A GitHub runner
        # starts with an empty cache, so this is what keeps a re-run from loading a page twice
        # in a day; the page is then skipped instead.
        self.state = state
        self.robots = robots or PoliteClient(interval=interval)
        # One throttle for robots.txt and page loads, so no two requests are < 3 s apart.
        self.throttle = self.robots.throttle
        self.timeout_ms = timeout_ms
        self.network_calls = 0
        self._pw = self._browser = self._context = None

    def __enter__(self) -> PlaywrightFetcher:
        return self

    def __exit__(self, *exc) -> None:
        for obj in (self._context, self._browser):
            if obj is not None:
                obj.close()
        if self._pw is not None:
            self._pw.stop()

    def purge_text_older_than(self, age: timedelta) -> int:
        """Delete cached page text older than ``age`` (owner condition: article text is never
        kept; the cache exists only to honour the once-a-day fetch rule). Failure markers
        are kept so failed pages are still not retried within a day."""
        import time

        n = 0
        if not self.cache_dir.exists():
            return 0
        for f in self.cache_dir.rglob("*.json"):
            if time.time() - f.stat().st_mtime > age.total_seconds():
                f.unlink()
                n += 1
        return n

    def cache_path(self, url: str) -> Path:
        host = urlsplit(url).netloc or "local"
        return self.cache_dir / host / f"{hashlib.sha1(url.encode()).hexdigest()[:16]}.json"

    def _load(self, path: Path) -> PageText:
        d = json.loads(path.read_text(encoding="utf-8"))
        return PageText(d["url"], d["text"], d.get("links", []),
                        datetime.fromisoformat(d["fetched_at"]))

    def _page(self):
        if self._context is None:
            from playwright.sync_api import sync_playwright

            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(headless=True)
            self._context = self._browser.new_context(user_agent=USER_AGENT)
            self._context.route("**/*", _only_page_requests)
        return self._context.new_page()

    def _failed_recently(self, path: Path) -> bool:
        return cache_is_fresh(path.with_suffix(".failed"), ONE_DAY)

    def _loaded_recently(self, url: str, max_age: timedelta) -> bool:
        if self.state is None:
            return False
        last = self.state.get(f"page_fetch:{url}")
        return bool(last) and datetime.now(UTC) - datetime.fromisoformat(last) < max_age

    def _mark_failed(self, path: Path, reason: str) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.with_suffix(".failed").write_text(reason, encoding="utf-8")

    def fetch(self, url: str, max_age: timedelta = ONE_DAY) -> PageText | None:
        if is_sportsbook(url):
            log.warning("refused %s: sportsbook domain", url)
            return None
        max_age = max(max_age, ONE_DAY)  # each HTML page at most once a day
        path = self.cache_path(url)
        if cache_is_fresh(path, max_age):
            return self._load(path)
        if self._failed_recently(path):
            return self._load(path) if path.exists() else None
        if self._loaded_recently(url, max_age):
            log.info("skipped %s: already loaded in the last day (no local cache)", url)
            return None
        try:
            self.robots.check_robots(url)
        except Exception as exc:  # disallowed, or robots.txt unreadable: don't fetch today
            log.warning("skipped %s: %s", url, exc)
            self._mark_failed(path, f"robots: {exc}")
            return None
        self.throttle.wait()
        self.network_calls += 1
        if self.state is not None:
            self.state.set(f"page_fetch:{url}", datetime.now(UTC).isoformat())
        page = None
        try:
            page = self._page()
            resp = page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            if resp is not None and resp.status >= 400:
                raise RuntimeError(f"HTTP {resp.status}")
            page.wait_for_timeout(1500)  # let client-side rendering settle
            text = page.inner_text("body")
            links = page.eval_on_selector_all(
                "a[href]", "els => els.map(e => ({text: e.innerText.trim(), href: e.href}))")
        except Exception as exc:  # network/browser errors: never fatal for the job
            self._mark_failed(path, f"{type(exc).__name__}: {exc}")
            if path.exists():
                log.warning("fetch %s failed (%s); using STALE cache", url, exc)
                return self._load(path)
            log.warning("fetch %s failed (%s); skipped", url, exc)
            return None
        finally:
            if page is not None:
                page.close()
        out = PageText(url, text, links, datetime.now(UTC))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"url": url, "text": text, "links": links,
                                    "fetched_at": out.fetched_at.isoformat()}), encoding="utf-8")
        return out
