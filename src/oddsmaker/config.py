"""Leagues, source codes and settings loaded from .env."""

from __future__ import annotations

import os
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data"
DEFAULT_DATABASE_URL = f"sqlite:///{(DATA_DIR / 'odds.db').as_posix()}"


@dataclass(frozen=True)
class League:
    code: str  # ours
    name: str
    fdcouk: str  # football-data.co.uk division
    odds_api: str  # The Odds API sport key
    fdorg: str  # football-data.org competition code
    espn: str  # ESPN site API league slug
    soccerdata: str  # soccerdata / Understat league id


# Source codes from CLAUDE.md. Verify each one the first time a source is used.
LEAGUES: dict[str, League] = {
    lg.code: lg
    for lg in (
        League("EPL", "Premier League", "E0", "soccer_epl", "PL", "eng.1", "ENG-Premier League"),
        League("LALIGA", "La Liga", "SP1", "soccer_spain_la_liga", "PD", "esp.1", "ESP-La Liga"),
        League("BUN", "Bundesliga", "D1", "soccer_germany_bundesliga", "BL1", "ger.1",
               "GER-Bundesliga"),
        League("SERIEA", "Serie A", "I1", "soccer_italy_serie_a", "SA", "ita.1", "ITA-Serie A"),
        League("LIGUE1", "Ligue 1", "F1", "soccer_france_ligue_one", "FL1", "fra.1",
               "FRA-Ligue 1"),
    )
}


class Settings(BaseModel):
    football_data_org_key: str | None = None
    odds_api_key: str | None = None
    database_url: str = DEFAULT_DATABASE_URL
    llm_provider: str = "anthropic"
    llm_model: str = "claude-haiku-5-5"
    anthropic_api_key: str | None = None
    min_ev: float = 0.03


def _resolve_sqlite_url(url: str) -> str:
    """Make relative SQLite paths (sqlite:///data/odds.db) relative to the repo root."""
    prefix = "sqlite:///"
    if url.startswith(prefix):
        path = Path(url[len(prefix):])
        if str(path) != ":memory:" and not path.is_absolute():
            return prefix + (REPO_ROOT / path).as_posix()
    return url


@lru_cache
def get_settings() -> Settings:
    load_dotenv(REPO_ROOT / ".env")
    env = {k: os.getenv(k.upper()) for k in Settings.model_fields}
    s = Settings(**{k: v for k, v in env.items() if v not in (None, "")})
    s.database_url = _resolve_sqlite_url(s.database_url)
    return s
