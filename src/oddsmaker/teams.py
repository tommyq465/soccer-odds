"""Canonical team IDs and alias resolution.

`config/teams.yaml` is the source of truth. `sync_teams` upserts it into `teams` and
`team_aliases`; `TeamResolver` maps (source, name) -> team_id with exact matches only and collects
anything it can't map so the caller can print it. It never guesses.
"""

from __future__ import annotations

import argparse
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path

import yaml
from sqlalchemy import select
from sqlalchemy.orm import Session

from oddsmaker.config import LEAGUES, REPO_ROOT
from oddsmaker.db.append_only import dialect_insert
from oddsmaker.db.models import Team, TeamAlias

TEAMS_YAML = REPO_ROOT / "config" / "teams.yaml"


@dataclass(frozen=True)
class TeamDef:
    id: str
    name: str
    league: str
    aliases: dict[str, tuple[str, ...]]  # source -> names


def load_team_config(path: Path = TEAMS_YAML) -> list[TeamDef]:
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    teams: list[TeamDef] = []
    seen_ids: set[str] = set()
    seen_alias: dict[tuple[str, str], str] = {}
    for league, block in raw.items():
        if league not in LEAGUES:
            raise ValueError(f"teams.yaml: unknown league {league!r}")
        for team_id, spec in (block or {}).items():
            if team_id in seen_ids:
                raise ValueError(f"teams.yaml: duplicate team id {team_id!r}")
            seen_ids.add(team_id)
            spec = dict(spec)
            name = spec.pop("name")
            aliases: dict[str, tuple[str, ...]] = {}
            for source, value in spec.items():
                names = (value,) if isinstance(value, str) else tuple(value)
                for alias in names:
                    key = (source, alias)
                    if key in seen_alias and seen_alias[key] != team_id:
                        raise ValueError(
                            f"teams.yaml: alias {alias!r} ({source}) maps to both "
                            f"{seen_alias[key]!r} and {team_id!r}"
                        )
                    seen_alias[key] = team_id
                aliases[source] = names
            teams.append(TeamDef(team_id, name, league, aliases))
    return teams


def sync_teams(session: Session, teams: list[TeamDef] | None = None) -> tuple[int, int]:
    """Upsert teams and aliases from the config. Returns (n_teams, n_aliases)."""
    teams = teams if teams is not None else load_team_config()
    team_rows = [{"id": t.id, "name": t.name, "league": t.league} for t in teams]
    alias_rows = [
        {"alias": a, "source": src, "team_id": t.id}
        for t in teams
        for src, names in t.aliases.items()
        for a in names
    ]
    if team_rows:
        stmt = dialect_insert(session, Team).values(team_rows)
        session.execute(stmt.on_conflict_do_update(
            index_elements=["id"],
            set_={"name": stmt.excluded.name, "league": stmt.excluded.league},
        ))
    if alias_rows:
        stmt = dialect_insert(session, TeamAlias).values(alias_rows)
        session.execute(stmt.on_conflict_do_update(
            index_elements=["alias", "source"], set_={"team_id": stmt.excluded.team_id}
        ))
    return len(team_rows), len(alias_rows)


@dataclass
class TeamResolver:
    """Exact (source, alias) -> team_id lookup. Unmapped names are recorded, not guessed."""

    lookup: dict[tuple[str, str], str]
    team_league: dict[str, str]
    unmapped: dict[tuple[str, str], set[str]] = field(default_factory=lambda: defaultdict(set))

    @classmethod
    def from_db(cls, session: Session) -> TeamResolver:
        lookup = {(a.source, a.alias): a.team_id for a in session.scalars(select(TeamAlias))}
        leagues = {t.id: t.league for t in session.scalars(select(Team))}
        return cls(lookup, leagues)

    @classmethod
    def from_db_engine(cls, engine) -> TeamResolver:
        with Session(engine) as s:
            return cls.from_db(s)

    @classmethod
    def from_config(cls, teams: list[TeamDef] | None = None) -> TeamResolver:
        teams = teams if teams is not None else load_team_config()
        lookup = {(s, a): t.id for t in teams for s, names in t.aliases.items() for a in names}
        return cls(lookup, {t.id: t.league for t in teams})

    def resolve(self, source: str, name: str, league: str | None = None) -> str | None:
        name = str(name).strip()
        team_id = self.lookup.get((source, name))
        if team_id is None or (league is not None and self.team_league.get(team_id) != league):
            self.unmapped[(source, league or "?")].add(name)
            return None
        return team_id

    def report_unmapped(self) -> str:
        if not self.unmapped:
            return "All team names mapped."
        lines = ["UNMAPPED team names (add them to config/teams.yaml; do not guess):"]
        for (source, league), names in sorted(self.unmapped.items()):
            lines.append(f"  [{source}] {league}: {', '.join(sorted(names))}")
        return "\n".join(lines)


def main(argv: list[str] | None = None) -> None:
    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine, session_scope

    parser = argparse.ArgumentParser(description="Sync config/teams.yaml into the database.")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    teams = load_team_config()
    n_alias = sum(len(v) for t in teams for v in t.aliases.values())
    if args.dry_run:
        print(f"[dry-run] would upsert {len(teams)} teams and {n_alias} aliases")
        return
    engine = get_engine()
    create_all(engine)
    with session_scope(engine) as s:
        n_t, n_a = sync_teams(s, teams)
    print(f"upserted {n_t} teams and {n_a} aliases")


if __name__ == "__main__":
    main()
