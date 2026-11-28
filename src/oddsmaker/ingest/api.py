"""JSON API client shared by the live ingest jobs (football-data.org, ESPN, FPL, Kalshi, Odds API).

These are documented or public JSON APIs, not HTML pages, so there is no robots.txt step (the hosts
serve none, or an HTML/403 page; see docs/sources.md). The other etiquette rules still hold:
descriptive User-Agent, minimum spacing between calls, and a file cache so re-runs inside the
cache window make no network call (on the same machine: a GitHub runner starts with an empty
cache, so there the scheduled cadence, not the cache, bounds the calls; see docs/schedule.md).

Secrets: query parameters named in ``secret_params`` never reach logs, exceptions or cache file
names. Request headers (where football-data.org's token lives) are never logged, never part of a
cache key and hidden from repr(). urllib3's DEBUG logging, which prints full URLs, is capped at
WARNING here.

football-data.org asks clients to read its rate-limit headers and throttle themselves:
``X-Requests-Available-Minute`` (calls left in the current minute) and ``X-RequestCounter-Reset``
(seconds until the counter resets). `RateLimitHeaders` waits for the reset when the budget is
used up and backs off on HTTP 429.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import requests

from oddsmaker.config import CACHE_DIR, MIN_REQUEST_INTERVAL_S, USER_AGENT
from oddsmaker.ingest.http import Throttle, cache_is_fresh

log = logging.getLogger(__name__)
logging.getLogger("urllib3").setLevel(logging.WARNING)  # DEBUG lines show query strings


class ApiError(RuntimeError):
    pass


@dataclass
class RateLimitHeaders:
    """Self-throttling from response headers (football-data.org style)."""

    remaining_header: str = "X-Requests-Available-Minute"
    reset_header: str = "X-RequestCounter-Reset"
    min_remaining: int = 1  # wait for the reset when this many or fewer calls are left
    sleep: Callable[[float], None] = time.sleep
    _wait_until: float = 0.0
    last_remaining: int | None = None
    last_reset: float | None = None

    def before_request(self) -> None:
        delay = self._wait_until - time.monotonic()
        if delay > 0:
            log.info("rate limit: waiting %.0fs for the counter reset", delay)
            self.sleep(delay)

    def after_response(self, resp) -> float | None:
        """Record the headers. Returns seconds to wait before retrying when the call hit 429."""
        rem = _int_header(resp.headers, self.remaining_header)
        reset = _int_header(resp.headers, self.reset_header)
        self.last_remaining, self.last_reset = rem, reset
        wait = float(reset if reset is not None else 60) + 1.0
        if resp.status_code == 429:
            self._wait_until = time.monotonic() + wait
            return wait
        if rem is not None and rem <= self.min_remaining:
            self._wait_until = time.monotonic() + wait
        return None


def _int_header(headers: Mapping[str, str], name: str) -> int | None:
    v = headers.get(name)  # requests' headers are case-insensitive
    try:
        return int(float(v)) if v is not None else None
    except ValueError:
        return None


@dataclass
class ApiClient:
    base_url: str
    name: str  # cache sub-directory and log label
    interval: float = MIN_REQUEST_INTERVAL_S
    headers: dict[str, str] = field(default_factory=dict, repr=False)  # may hold a token
    secret_params: tuple[str, ...] = ()
    rate_limit: RateLimitHeaders | None = None
    cache_dir: Path = CACHE_DIR / "api"
    session: requests.Session | None = None
    max_retries_429: int = 2
    timeout: int = 30
    network_calls: int = 0
    last_response_headers: dict[str, str] = field(default_factory=dict)
    # When the data returned by the last get_json was fetched from the network (the cache file's
    # mtime on a cache hit). Use it as a snapshot's taken_at, never the time of the read.
    last_fetched_at: datetime | None = None

    def __post_init__(self) -> None:
        self.session = self.session or requests.Session()
        self.session.headers["User-Agent"] = USER_AGENT
        self.throttle = Throttle(self.interval)

    # -- helpers ------------------------------------------------------------------------------
    def _public_params(self, params: Mapping[str, Any] | None) -> dict[str, Any]:
        return {k: v for k, v in sorted((params or {}).items()) if k not in self.secret_params}

    def describe(self, path: str, params: Mapping[str, Any] | None = None) -> str:
        """Log-safe description of a request (secrets removed)."""
        pub = self._public_params(params)
        return f"{self.name} {path}" + (f" {pub}" if pub else "")

    def cache_path(self, path: str, params: Mapping[str, Any] | None) -> Path:
        key = json.dumps([path, self._public_params(params)], sort_keys=True, default=str)
        digest = hashlib.sha1(key.encode()).hexdigest()[:16]
        slug = path.strip("/").replace("/", "_")[:60] or "root"
        return self.cache_dir / self.name / f"{slug}-{digest}.json"

    # -- fetching -----------------------------------------------------------------------------
    def get_json(
        self, path: str, params: Mapping[str, Any] | None = None,
        max_age: timedelta | None = timedelta(minutes=30), use_cache: bool = True,
        write_cache: bool = True,
    ) -> Any:
        """GET base_url+path and parse JSON. Served from cache when younger than ``max_age``.

        ``use_cache=False`` always calls the network (and still writes the cache).
        """
        cpath = self.cache_path(path, params)
        if use_cache and max_age is not None and cache_is_fresh(cpath, max_age):
            self.last_fetched_at = datetime.fromtimestamp(cpath.stat().st_mtime, UTC)
            return json.loads(cpath.read_bytes())
        resp = self._request(path, params)
        self.last_fetched_at = datetime.now(UTC)
        if write_cache:
            cpath.parent.mkdir(parents=True, exist_ok=True)
            cpath.write_bytes(resp.content)
        return resp.json()

    def _request(self, path: str, params: Mapping[str, Any] | None):
        desc = self.describe(path, params)
        hdrs = dict(self.headers)
        for attempt in range(self.max_retries_429 + 1):
            if self.rate_limit:
                self.rate_limit.before_request()
            self.throttle.wait()
            self.network_calls += 1
            try:
                resp = self.session.get(self.base_url + path, params=dict(params or {}),
                                        headers=hdrs, timeout=self.timeout)
            except requests.RequestException as exc:
                # The exception text can contain the full URL (and a key in the query string).
                raise ApiError(f"{desc}: {type(exc).__name__}") from None
            self.last_response_headers = dict(resp.headers)
            retry_in = self.rate_limit.after_response(resp) if self.rate_limit else None
            if resp.status_code == 429 and attempt < self.max_retries_429:
                log.warning("%s: HTTP 429, retrying in %.0fs", desc, retry_in or 60)
                if not self.rate_limit:
                    time.sleep(60)
                continue
            if not resp.ok:
                body = resp.text[:200].replace("\n", " ")
                for k in self.secret_params:
                    v = (params or {}).get(k)
                    if v:
                        body = body.replace(str(v), "***")
                raise ApiError(f"{desc}: HTTP {resp.status_code} {body}")
            return resp
        raise ApiError(f"{desc}: still rate limited after {self.max_retries_429} retries")
