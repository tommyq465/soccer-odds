"""Current squads, for the team-news squad check (a record counts only if the player is in the
squad of the team it names).

- EPL: the FPL bootstrap feed (one call, cached 1 h; the same call ingest/fpl_injuries.py makes):
  every player's club, as first + second name and the short web name.
- LALIGA, BUN, SERIEA, LIGUE1: ESPN's site API, `/{league}/teams` (cached 1 day) to find each
  club's ESPN id, then `/{league}/teams/{id}/roster` (cached 1 day; one call per club, only for
  clubs playing in the window). Checked 2026-11-28: returns the first-team squad (e.g. 28 players).
  ESPN's EPL rosters exist too, but FPL is the league's own list.

Any failure (network, schema change, unmapped club) gives None for that team: the check is then
skipped for it ("unchecked"), never a reason to drop records.
"""

from __future__ import annotations

import logging
from datetime import timedelta

from oddsmaker.config import LEAGUES
from oddsmaker.ingest.api import ApiClient, ApiError
from oddsmaker.teams import TeamResolver

log = logging.getLogger(__name__)

ESPN_BASE = "https://site.api.espn.com/apis/site/v2/sports/soccer"


class Squads:
    def __init__(self, fpl_client=None, espn_client=None, resolver: TeamResolver | None = None):
        self._fpl_client = fpl_client
        self._espn_client = espn_client
        self.resolver = resolver or TeamResolver.from_config()
        self._fpl: dict[str, list[str]] | None = None
        self._espn_ids: dict[str, dict[str, str]] = {}  # league -> team_id -> ESPN id
        self._cache: dict[tuple[str, str], list[str] | None] = {}

    # -- EPL: FPL ---------------------------------------------------------------------------
    def _fpl_squads(self) -> dict[str, list[str]]:
        if self._fpl is None:
            self._fpl = {}
            try:
                if self._fpl_client is None:
                    from oddsmaker.ingest.fpl_injuries import make_client

                    self._fpl_client = make_client()
                data = self._fpl_client.get_json("/bootstrap-static/",
                                                 max_age=timedelta(hours=1))
                clubs = {t["id"]: self.resolver.resolve("fpl", t["name"], "EPL")
                         for t in data.get("teams", [])}
                for p in data.get("elements", []):
                    team = clubs.get(p.get("team"))
                    if team is None:
                        continue
                    full = f"{p.get('first_name', '')} {p.get('second_name', '')}".strip()
                    self._fpl.setdefault(team, []).extend(
                        n for n in (full, p.get("web_name")) if n)
            except (ApiError, KeyError, TypeError, ValueError) as exc:
                log.warning("FPL squads unavailable: %s", exc)
        return self._fpl

    # -- other leagues: ESPN ------------------------------------------------------------------
    def _espn(self) -> ApiClient:
        if self._espn_client is None:
            self._espn_client = ApiClient(ESPN_BASE, "espn_rosters")
        return self._espn_client

    def _espn_team_ids(self, league: str) -> dict[str, str]:
        if league not in self._espn_ids:
            ids = {}
            slug = LEAGUES[league].espn
            try:
                data = self._espn().get_json(f"/{slug}/teams", max_age=timedelta(days=1))
                for t in data["sports"][0]["leagues"][0]["teams"]:
                    team = t["team"]
                    tid = self.resolver.resolve("espn", team.get("displayName", ""), league)
                    if tid is not None:
                        ids[tid] = str(team["id"])
            except (ApiError, KeyError, IndexError, TypeError, ValueError) as exc:
                log.warning("ESPN teams %s unavailable: %s", slug, exc)
            self._espn_ids[league] = ids
        return self._espn_ids[league]

    def _espn_roster(self, league: str, team_id: str) -> list[str] | None:
        espn_id = self._espn_team_ids(league).get(team_id)
        if espn_id is None:
            log.warning("no ESPN id for %s (%s); squad check skipped", team_id, league)
            return None
        slug = LEAGUES[league].espn
        try:
            data = self._espn().get_json(f"/{slug}/teams/{espn_id}/roster",
                                         max_age=timedelta(days=1))
            names = []
            for a in data.get("athletes") or []:
                names += [n for n in (a.get("displayName"), a.get("fullName")) if n]
            return names or None
        except (ApiError, TypeError, ValueError, AttributeError) as exc:
            log.warning("ESPN roster %s %s unavailable: %s", slug, team_id, exc)
            return None

    # -- public -------------------------------------------------------------------------------
    def players(self, league: str, team_id: str) -> list[str] | None:
        """Names of the team's current squad, or None when unknown."""
        key = (league, team_id)
        if key not in self._cache:
            if league == "EPL":
                self._cache[key] = self._fpl_squads().get(team_id) or None
            else:
                self._cache[key] = self._espn_roster(league, team_id)
        return self._cache[key]
