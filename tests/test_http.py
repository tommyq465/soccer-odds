import time

import pytest
import requests

from oddsmaker.ingest.http import PoliteClient, RobotsDisallowed, Throttle

ROBOTS = "User-agent: *\nDisallow:\n\nUser-agent: oddsmaker\nDisallow: /private/\n"


class FakeResp:
    def __init__(self, status=200, body=b"data"):
        self.status_code, self.content = status, body
        self.text = body.decode()
        self.ok = status < 400

    def raise_for_status(self):
        if not self.ok:
            raise requests.HTTPError(str(self.status_code))


class FakeSession:
    def __init__(self, routes):
        self.routes, self.calls, self.headers = routes, [], {}

    def get(self, url, timeout=None):
        self.calls.append(url)
        r = self.routes.get(url, FakeResp(404, b""))
        if isinstance(r, Exception):
            raise r
        return r


def client(tmp_path, routes, interval=0.0):
    routes.setdefault("https://ex.com/robots.txt", FakeResp(body=ROBOTS.encode()))
    return PoliteClient(interval=interval, session=FakeSession(routes),
                        robots_dir=tmp_path / "robots")


def test_throttle_spacing():
    t = Throttle(0.05)
    start = time.perf_counter()
    for _ in range(3):
        t.wait()
    assert time.perf_counter() - start >= 0.1


def test_cache_hit_avoids_network(tmp_path):
    c = client(tmp_path, {"https://ex.com/a.csv": FakeResp(body=b"x")})
    path = tmp_path / "a.csv"
    assert c.get_cached("https://ex.com/a.csv", path) == b"x"
    assert c.get_cached("https://ex.com/a.csv", path) == b"x"
    assert c.session.calls.count("https://ex.com/a.csv") == 1
    assert c.session.calls.count("https://ex.com/robots.txt") == 1


def test_404_returns_none_and_stale_cache_fallback(tmp_path):
    c = client(tmp_path, {"https://ex.com/b.csv": requests.ConnectionError("down")})
    assert c.get_cached("https://ex.com/missing.csv", tmp_path / "m.csv") is None
    stale = tmp_path / "b.csv"
    stale.write_bytes(b"old")
    assert c.get_cached("https://ex.com/b.csv", stale, max_age=None) == b"old"  # fresh cache
    assert c.get_cached("https://ex.com/b.csv", stale, max_age=__import__("datetime")
                        .timedelta(seconds=0)) == b"old"  # network fails -> stale


def test_robots_disallow_blocks_request(tmp_path):
    c = client(tmp_path, {"https://ex.com/private/x.csv": FakeResp()})
    with pytest.raises(RobotsDisallowed):
        c.get_cached("https://ex.com/private/x.csv", tmp_path / "x.csv")
    assert "https://ex.com/private/x.csv" not in c.session.calls
