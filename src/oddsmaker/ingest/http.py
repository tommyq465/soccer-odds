"""Polite HTTP client: robots.txt, descriptive User-Agent, minimum spacing, file cache.

Every external download in the ingest layer goes through here (Understat reuses the session,
throttle and robots check) so the etiquette rules in CLAUDE.md hold everywhere:
robots.txt respected, >= 3 s between requests, responses cached, each page at most once a day.
"""

from __future__ import annotations

import logging
import time
from datetime import timedelta
from pathlib import Path
from urllib.parse import urlsplit
from urllib.robotparser import RobotFileParser

import requests

from oddsmaker.config import CACHE_DIR, MIN_REQUEST_INTERVAL_S, USER_AGENT

log = logging.getLogger(__name__)

ONE_DAY = timedelta(days=1)
ROBOTS_CACHE = CACHE_DIR / "robots"
ROBOTS_TOKEN = "oddsmaker"  # product token we match against robots.txt groups


class RobotsDisallowed(RuntimeError):
    pass


class Throttle:
    """Blocks so that consecutive calls are at least `interval` seconds apart."""

    def __init__(self, interval: float = MIN_REQUEST_INTERVAL_S):
        self.interval = interval
        self._last = 0.0

    def wait(self) -> None:
        # time.sleep can return early (coarse timers, notably on Windows), so loop until the
        # full interval has really elapsed.
        while (remaining := self._last + self.interval - time.monotonic()) > 0:
            time.sleep(remaining)
        self._last = time.monotonic()


def cache_is_fresh(path: Path, max_age: timedelta | None) -> bool:
    """max_age=None means the cached file never expires (e.g. a completed season)."""
    if not path.exists() or path.stat().st_size == 0:
        return False
    if max_age is None:
        return True
    return (time.time() - path.stat().st_mtime) < max_age.total_seconds()


class PoliteClient:
    def __init__(
        self,
        interval: float = MIN_REQUEST_INTERVAL_S,
        user_agent: str = USER_AGENT,
        session: requests.Session | None = None,
        robots_dir: Path = ROBOTS_CACHE,
    ):
        self.session = session or requests.Session()
        self.session.headers["User-Agent"] = user_agent
        self.throttle = Throttle(interval)
        self.robots_dir = robots_dir
        self.network_calls = 0
        self._robots: dict[str, RobotFileParser] = {}

    # -- robots.txt -------------------------------------------------------------------------
    def _robots_for(self, url: str) -> RobotFileParser:
        parts = urlsplit(url)
        host = parts.netloc
        if host in self._robots:
            return self._robots[host]
        path = self.robots_dir / f"{host}.txt"
        rp = RobotFileParser()
        if cache_is_fresh(path, ONE_DAY):
            body = path.read_text(encoding="utf-8", errors="replace")
        else:
            self.throttle.wait()
            self.network_calls += 1
            resp = self.session.get(f"{parts.scheme}://{host}/robots.txt", timeout=30)
            if resp.status_code == 404:
                body = ""  # no robots.txt: everything allowed
            elif resp.ok:
                body = resp.text
                if body.lstrip().startswith("<"):
                    log.warning("%s/robots.txt returned HTML; treating as no rules", host)
                    body = ""
            else:
                raise RobotsDisallowed(f"robots.txt for {host} returned {resp.status_code}")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(body, encoding="utf-8")
        rp.parse(body.splitlines())
        self._robots[host] = rp
        return rp

    def check_robots(self, url: str) -> None:
        if not self._robots_for(url).can_fetch(ROBOTS_TOKEN, url):
            raise RobotsDisallowed(f"robots.txt disallows {url} for {ROBOTS_TOKEN}")

    # -- fetching ---------------------------------------------------------------------------
    def get_cached(
        self, url: str, cache_path: Path, max_age: timedelta | None = ONE_DAY, timeout: int = 30
    ) -> bytes | None:
        """Return the body from cache if fresh, else download (throttled) and cache it.

        Returns None on 404. On other errors, falls back to a stale cache if one exists.
        """
        if cache_is_fresh(cache_path, max_age):
            return cache_path.read_bytes()
        self.check_robots(url)
        self.throttle.wait()
        self.network_calls += 1
        try:
            resp = self.session.get(url, timeout=timeout)
            if resp.status_code == 404:
                log.warning("404 %s", url)
                return None
            resp.raise_for_status()
        except requests.RequestException as exc:
            if cache_path.exists():
                log.warning("fetch failed (%s); using STALE cache %s", exc, cache_path)
                return cache_path.read_bytes()
            raise
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_bytes(resp.content)
        return resp.content
