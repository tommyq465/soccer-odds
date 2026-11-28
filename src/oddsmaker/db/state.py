"""Run state kept in the database (Phase 6): key/value markers and the API usage logs.

GitHub Actions runners start with an empty disk, so anything a later run must remember lives
here instead of in data/: the team-news "already read this preview" hashes, page-fetch dates
(each HTML page at most once a day, even across re-runs), last-run markers, the data-QA failure
signature, and the LLM / Odds API usage logs that the budget guards read.

Only SQLAlchemy is imported, so the light-weight workflow gates can use this module.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, func, select
from sqlalchemy.orm import Session

from oddsmaker.db.append_only import dialect_insert
from oddsmaker.db.models import JobState, LLMUsage, OddsApiUsage


class DbState:
    """Key/value store on the job_state table (JSON values). Each call commits on its own."""

    def __init__(self, engine: Engine):
        self.engine = engine

    def get(self, key: str, default: Any = None) -> Any:
        with Session(self.engine) as s:
            row = s.get(JobState, key)
            return default if row is None else json.loads(row.value)

    def set(self, key: str, value: Any, now: datetime | None = None) -> None:
        now = now or datetime.now(UTC)
        with Session(self.engine) as s:
            stmt = dialect_insert(s, JobState).values(key=key, value=json.dumps(value),
                                                     updated_at=now)
            s.execute(stmt.on_conflict_do_update(
                index_elements=["key"], set_={"value": stmt.excluded.value,
                                              "updated_at": stmt.excluded.updated_at}))
            s.commit()


class FileState:
    """The same interface on JSON files in a folder (tests and local runs without a DB)."""

    def __init__(self, folder: Path):
        self.folder = Path(folder)

    def _path(self, key: str) -> Path:
        safe = "".join(c if c.isalnum() or c in "-_." else "_" for c in key)
        return self.folder / f"{safe}.json"

    def get(self, key: str, default: Any = None) -> Any:
        p = self._path(key)
        return json.loads(p.read_text(encoding="utf-8")) if p.exists() else default

    def set(self, key: str, value: Any, now: datetime | None = None) -> None:
        p = self._path(key)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(value), encoding="utf-8")


# --- LLM usage ----------------------------------------------------------------------------------

def record_llm_usage(engine: Engine, entry: dict) -> None:
    with Session(engine) as s:
        s.add(LLMUsage(
            at=datetime.fromisoformat(entry["at"]), agent=entry["agent"],
            provider=entry["provider"], model=entry["model"], attempt=entry["attempt"],
            input_tokens=entry["input_tokens"], output_tokens=entry["output_tokens"],
            cost_usd=entry.get("cost_usd"), ok=bool(entry["ok"]),
            problems=json.dumps(entry.get("problems") or [])))
        s.commit()


def llm_tokens_since(engine: Engine, provider: str, model: str, since: datetime) -> int:
    with Session(engine) as s:
        q = select(func.coalesce(func.sum(LLMUsage.input_tokens + LLMUsage.output_tokens), 0)
                   ).where(LLMUsage.provider == provider, LLMUsage.model == model,
                           LLMUsage.at >= since)
        return int(s.execute(q).scalar() or 0)


# --- one-time import of the old file logs -------------------------------------------------------

def _aware(ts: datetime) -> datetime:
    return ts if ts.tzinfo else ts.replace(tzinfo=UTC)


def import_usage_logs(engine: Engine, llm_log: Path, odds_log: Path) -> dict[str, int]:
    """Merge data/llm_usage.jsonl and data/odds_api_usage.jsonl into their tables.

    Rows are matched on (at, agent, model, attempt) / (ts, endpoint, sport), so a table that
    already has newer rows still receives the older file rows, and re-running imports nothing
    twice. Unreadable lines are counted, not silently dropped."""
    out = {"llm_usage": 0, "odds_api_usage": 0, "skipped_lines": 0}
    with Session(engine) as s:
        if llm_log.exists():
            have = {(_aware(a), g, m, n) for a, g, m, n in s.execute(
                select(LLMUsage.at, LLMUsage.agent, LLMUsage.model, LLMUsage.attempt))}
            for line in llm_log.read_text(encoding="utf-8").splitlines():
                try:
                    e = json.loads(line)
                    at = _aware(datetime.fromisoformat(e["at"]))
                    key = (at, e.get("agent", ""), e.get("model", ""), int(e.get("attempt") or 1))
                    if key in have:
                        continue
                    have.add(key)
                    s.add(LLMUsage(
                        at=at, agent=key[1], provider=e.get("provider", ""), model=key[2],
                        attempt=key[3], input_tokens=int(e.get("input_tokens") or 0),
                        output_tokens=int(e.get("output_tokens") or 0),
                        cost_usd=e.get("cost_usd"), ok=bool(e.get("ok")),
                        problems=json.dumps(e.get("problems") or [])))
                    out["llm_usage"] += 1
                except (ValueError, KeyError, TypeError):
                    out["skipped_lines"] += bool(line.strip())
        if odds_log.exists():
            have = {(_aware(t), ep, sp) for t, ep, sp in s.execute(
                select(OddsApiUsage.ts, OddsApiUsage.endpoint, OddsApiUsage.sport))}
            for line in odds_log.read_text(encoding="utf-8").splitlines():
                try:
                    e = json.loads(line)
                    ts = _aware(datetime.fromisoformat(e["ts"]))
                    key = (ts, e.get("endpoint", ""), e.get("sport", ""))
                    if key in have:
                        continue
                    have.add(key)
                    s.add(OddsApiUsage(
                        ts=ts, endpoint=key[1], sport=key[2], status=int(e.get("status") or 0),
                        remaining=e.get("remaining"), used=e.get("used"), last=e.get("last")))
                    out["odds_api_usage"] += 1
                except (ValueError, KeyError, TypeError):
                    out["skipped_lines"] += bool(line.strip())
        s.commit()
    return out
