"""Leagues, source codes and settings loaded from .env."""

from __future__ import annotations

import os
from dataclasses import dataclass
from datetime import date
from functools import lru_cache
from pathlib import Path

from dotenv import load_dotenv
from pydantic import BaseModel, SecretStr


def _is_project_root(d: Path) -> bool:
    return (d / "pyproject.toml").is_file() and (d / "config" / "teams.yaml").is_file()


def find_project_root() -> Path:
    """The project folder holding config/, reports/ and data/.

    1. ODDSMAKER_HOME, when set;
    2. the source checkout this package was imported from (src/oddsmaker -> two levels up), for
       `python -m` from the repo, PYTHONPATH=src and editable installs;
    3. the working directory or its nearest parent that is the project: a regular
       `pip install .` puts the package in site-packages, where (2) would point at lib/python3.x
       (the Phase 6 GitHub Actions failure), while the workflow runs from the checkout;
    4. otherwise the working directory (paths then fail loudly where a file is read).
    """
    env = os.environ.get("ODDSMAKER_HOME")
    if env:
        return Path(env).resolve()
    here = Path(__file__).resolve().parents[2]
    if _is_project_root(here):
        return here
    cwd = Path.cwd().resolve()
    return next((d for d in (cwd, *cwd.parents) if _is_project_root(d)), cwd)


REPO_ROOT = find_project_root()
# ODDSMAKER_DATA_DIR overrides the data folder (cache, local SQLite) when the package runs
# outside a source checkout; production uses DATABASE_URL for the database itself.
DATA_DIR = Path(os.environ.get("ODDSMAKER_DATA_DIR") or REPO_ROOT / "data")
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
    # SecretStr: repr()/str() print '**********', so keys never land in logs or tracebacks.
    football_data_org_key: SecretStr | None = None
    odds_api_key: SecretStr | None = None
    database_url: str = DEFAULT_DATABASE_URL
    # Free by default (Groq free plan, as in production); anthropic is paid and must be set
    # explicitly in .env (free-tier-guard, Phase 8).
    llm_provider: str = "groq"
    llm_model: str = "openai/gpt-oss-120b"
    # SecretStr: repr()/str() print '**********', so the key never lands in logs or tracebacks.
    anthropic_api_key: SecretStr | None = None
    ollama_host: str = "http://localhost:11434"
    ollama_num_ctx: int = 16384  # context window requested from Ollama (tokens)
    groq_api_key: SecretStr | None = None
    groq_tpm: int = 8000  # Groq free plan, openai/gpt-oss-120b (checked 2026-11-28)
    groq_rpm: int = 30
    groq_tpd: int = 200_000
    # gpt-oss: low | medium | high. Low by default (Phase 6): fewer reasoning tokens per call.
    groq_reasoning_effort: str = "low"
    # Used when the primary model's daily token budget runs low (Groq gives each model its own
    # daily quota). Empty = no fallback; matches are deferred instead.
    groq_fallback_model: str = "openai/gpt-oss-20b"
    # Not used for pricing: config/pricing.yaml's fitted min_ev is authoritative (pricing rules
    # frozen 2026-11-16; user decision 2026-11-19). price_upcoming warns when this differs.
    min_ev: float = 0.03


def normalize_database_url(url: str) -> str:
    """Relative SQLite paths (sqlite:///data/odds.db) become relative to the repo root, and a
    Postgres URL as Supabase prints it (postgresql:// or postgres://) gets the psycopg 3 driver
    (postgresql+psycopg://). Other URLs are returned unchanged."""
    url = url.strip()
    prefix = "sqlite:///"
    if url.startswith(prefix):
        path = Path(url[len(prefix):])
        if str(path) != ":memory:" and not path.is_absolute():
            return prefix + (REPO_ROOT / path).as_posix()
        return url
    for scheme in ("postgres://", "postgresql://"):
        if url.startswith(scheme):
            return "postgresql+psycopg://" + url[len(scheme):]
    return url



@lru_cache
def get_settings() -> Settings:
    load_dotenv(REPO_ROOT / ".env")
    env = {k: os.getenv(k.upper()) for k in Settings.model_fields}
    s = Settings(**{k: v for k, v in env.items() if v not in (None, "")})
    s.database_url = normalize_database_url(s.database_url)
    return s


# --- HTTP etiquette and seasons -------------------------------------------------------------

USER_AGENT = (
    "oddsmaker/0.1 (university Applied AI project; non-commercial research; "
    "polite: >=3s between requests, cached daily)"
)
MIN_REQUEST_INTERVAL_S = 3.0
CACHE_DIR = DATA_DIR / "cache"
FIRST_SEASON = "1718"


def season_code(start_year: int) -> str:
    """2025 -> '2526'."""
    return f"{start_year % 100:02d}{(start_year + 1) % 100:02d}"


def season_start_year(code: str) -> int:
    """'2526' -> 2025 (assumes 2000s)."""
    return 2000 + int(code[:2])


def current_season(today: date | None = None) -> str:
    """European seasons start in July/August; July 1 is the cut-over."""
    today = today or date.today()
    return season_code(today.year if today.month >= 7 else today.year - 1)


def seasons_between(first: str = FIRST_SEASON, last: str | None = None) -> list[str]:
    last = last or current_season()
    return [season_code(y) for y in range(season_start_year(first), season_start_year(last) + 1)]


def require_production_db() -> None:
    """On GitHub Actions, refuse to run without a Postgres DATABASE_URL.

    Without the secret, jobs would silently use an empty SQLite file on the runner: no history,
    no credit dedupe, and nothing saved. Locally this is a no-op.
    """
    if os.environ.get("GITHUB_ACTIONS") == "true" and not get_settings().database_url.startswith(
            "postgresql"):
        raise SystemExit("DATABASE_URL is not a Postgres URL: add the DATABASE_URL secret "
                         "(Supabase) to the repository's Actions secrets")
