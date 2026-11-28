"""Data-QA agent: explains failed validations and proposes team-alias mappings.

Run: python -m oddsmaker.jobs.validate --qa      (the agent runs only when a check FAILs)
     python -m oddsmaker.agents.data_qa          (same: validates first, exits if nothing FAILs)

- Input: the FAIL checks from jobs/validate.py (name, detail, offending rows) and, for unmapped
  team names (check 3), the canonical teams of that league with their known aliases.
- The LLM returns JSON: one alias proposal per unmapped name (team_id or null, confidence,
  reasoning) and one explanation per failed check (likely causes, suggested actions).
- Deterministic code validates the reply (only the names and checks it was given; team_ids must
  exist in that league) and writes reports/qa/<date>.md.
- Alias proposals with confidence >= 0.95 are auto-applied to config/teams.yaml (owner rule,
  2026-11-19) when deterministic guards also pass: the name is still unmapped for that source,
  the team is in the league the name came from, and the edited file still loads. Each applied
  alias is logged in the report and appended to reports/qa/applied_aliases.jsonl. Everything
  else waits for the owner as a ready-to-paste proposal in the report.
- Unchanged failures (same checks, counts and rows as the last report) do not call the LLM
  again; the last report still stands (signature in the job_state table when run from
  validate, so a fresh GitHub runner remembers it; reports/qa/last_failures.json otherwise).
- The agent never writes to the database. The aliases reach `team_aliases` on the next ingest
  (every ingest syncs config/teams.yaml).
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import re
from datetime import UTC, datetime
from pathlib import Path

import yaml
from pydantic import BaseModel, Field

from oddsmaker.agents.llm import LLM, LLMError, get_llm
from oddsmaker.config import REPO_ROOT
from oddsmaker.teams import TEAMS_YAML, load_team_config

log = logging.getLogger(__name__)

AGENT = "data_qa"
QA_DIR = REPO_ROOT / "reports" / "qa"
AUTO_APPLY_CONFIDENCE = 0.95
MAX_ROWS_TO_LLM = 20


class AliasProposal(BaseModel):
    source: str
    league: str
    alias: str
    team_id: str | None
    confidence: float = Field(ge=0.0, le=1.0)
    reasoning: str


class CheckExplanation(BaseModel):
    check: str
    summary: str
    likely_causes: list[str]
    suggested_actions: list[str]


class QAOutput(BaseModel):
    aliases: list[AliasProposal]
    explanations: list[CheckExplanation]


SYSTEM = """You are the data-QA assistant of a football odds database. A validation job failed.

You receive the failed checks (name, detail, offending rows) and, when team names from a data
source could not be mapped to our canonical teams, the candidate teams of that league with the
aliases other sources use for them.

Return JSON with:
- aliases: exactly one entry per unmapped name you were given (same source, league and alias
  text). team_id: the canonical team id it refers to, or null if none of the candidates fits
  (e.g. a newly promoted team we have not added). confidence: 0 to 1 that the mapping is right.
  Use >= 0.95 only when the name is unambiguous (a spelling or accent variant, or a well-known
  short form of exactly one candidate). Two clubs from the same city or similar names
  (e.g. Manchester United/City, Inter/Internazionale vs Milan) need care. reasoning: one
  sentence.
- explanations: one entry per failed check other than the team-name check: a short summary of
  what the rows show, likely causes, and concrete next steps for the owner (which job to re-run,
  what to look at). Do not invent facts about rows you were not shown.
You only propose; you never change data."""


# --- inputs ----------------------------------------------------------------------------------

def unmapped_names(results) -> dict[tuple[str, str], list[str]]:
    out = {}
    for c in results:
        if c.status == "FAIL" and c.name.startswith("3."):
            out.update(c.data.get("unmapped", {}))
    return out


def candidates(league: str, teams=None) -> list[dict]:
    teams = teams if teams is not None else load_team_config()
    return [{"team_id": t.id, "name": t.name,
             "aliases": {src: list(v) for src, v in t.aliases.items()}}
            for t in teams if league in ("?", t.league)]


def build_prompt(results, teams=None) -> tuple[str, dict]:
    failed = [c for c in results if c.status == "FAIL"]
    unmapped = unmapped_names(results)
    payload = {
        "failed_checks": [{"check": c.name, "detail": c.detail, "count": c.count,
                           "rows": [list(map(str, r)) for r in c.rows[:MAX_ROWS_TO_LLM]]}
                          for c in failed if not c.name.startswith("3.")],
        "unmapped_team_names": [
            {"source": src, "league": lg, "names": names,
             "candidates": candidates(lg, teams)} for (src, lg), names in unmapped.items()],
    }
    return json.dumps(payload, indent=1, ensure_ascii=False, default=str), payload


def check_output(out: QAOutput, payload: dict, teams) -> list[str]:
    problems = []
    want = {(u["source"], u["league"], n) for u in payload["unmapped_team_names"]
            for n in u["names"]}
    got = [(a.source, a.league, a.alias) for a in out.aliases]
    if missing := want - set(got):
        problems.append(f"missing alias entries for: {sorted(missing)}")
    if extra := set(got) - want:
        problems.append(f"alias entries for names not given: {sorted(extra)}")
    if len(got) != len(set(got)):
        problems.append("an unmapped name appears more than once in aliases")
    team_league = {t.id: t.league for t in teams}
    for a in out.aliases:
        if a.team_id is not None and team_league.get(a.team_id) is None:
            problems.append(f"{a.alias}: unknown team_id {a.team_id!r}")
        elif a.team_id is not None and a.league != "?" and team_league[a.team_id] != a.league:
            problems.append(f"{a.alias}: team {a.team_id} is not in {a.league}")
    checks = {c["check"] for c in payload["failed_checks"]}
    explained = {e.check for e in out.explanations}
    if checks - explained:
        problems.append(f"no explanation for: {sorted(checks - explained)}")
    if explained - checks:
        problems.append(f"explanations for checks that did not fail: {sorted(explained - checks)}")
    return problems


# --- teams.yaml editing (deterministic) ------------------------------------------------------

def _yaml_scalar(v: str) -> str:
    try:
        if yaml.safe_load(f"k: {v}")["k"] == v and "," not in v and "}" not in v:
            return v
    except yaml.YAMLError:
        pass
    return json.dumps(v, ensure_ascii=False)  # JSON strings are valid YAML double-quoted scalars


def add_alias(path: Path, team_id: str, source: str, alias: str) -> None:
    """Add ``alias`` for ``source`` to ``team_id``'s flow mapping in teams.yaml, in place.

    Raises ValueError (file unchanged) if the line is not found or the result does not load.
    """
    text = path.read_text(encoding="utf-8")
    pat = re.compile(rf"^(  {re.escape(team_id)}: )\{{(.*)\}}[ \t]*$", re.M)
    m = pat.search(text)
    if m is None:
        raise ValueError(f"team {team_id} not found as a one-line mapping in {path.name}")
    spec = yaml.safe_load("{" + m.group(2) + "}")
    cur = spec.get(source)
    if cur is None:
        spec[source] = alias
    else:
        names = [cur] if isinstance(cur, str) else list(cur)
        if alias in names:
            return
        spec[source] = names + [alias]

    def fmt(v):
        if isinstance(v, list):
            return "[" + ", ".join(_yaml_scalar(x) for x in v) + "]"
        return _yaml_scalar(v)

    inner = ", ".join(f"{k}: {fmt(v)}" for k, v in spec.items())
    new_text = text[:m.start()] + m.group(1) + "{" + inner + "}" + text[m.end():]
    path.write_text(new_text, encoding="utf-8")
    try:
        load_team_config(path)
    except Exception as exc:
        path.write_text(text, encoding="utf-8")
        raise ValueError(f"edited teams.yaml did not load ({exc}); reverted") from exc


def apply_aliases(out: QAOutput, teams_path: Path, now: datetime, log_path: Path) -> list[dict]:
    """Auto-apply proposals with confidence >= 0.95 that pass the deterministic guards."""
    applied = []
    for a in out.aliases:
        if a.team_id is None or a.confidence < AUTO_APPLY_CONFIDENCE:
            continue
        teams = load_team_config(teams_path)
        lookup = {(src, n): t.id for t in teams for src, ns in t.aliases.items() for n in ns}
        if (a.source, a.alias) in lookup:
            log.info("alias %r (%s) already mapped; skipped", a.alias, a.source)
            continue
        try:
            add_alias(teams_path, a.team_id, a.source, a.alias)
        except ValueError as exc:
            log.warning("could not apply alias %r -> %s: %s", a.alias, a.team_id, exc)
            continue
        entry = {"at": now.isoformat(timespec="seconds"), "source": a.source,
                 "league": a.league, "alias": a.alias, "team_id": a.team_id,
                 "confidence": a.confidence, "reasoning": a.reasoning}
        applied.append(entry)
        log_path.parent.mkdir(parents=True, exist_ok=True)
        with log_path.open("a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    return applied


# --- report ----------------------------------------------------------------------------------

def render_report(now: datetime, results, out: QAOutput | None, applied: list[dict],
                  error: str | None, cost: float | None, model: str) -> str:
    failed = [c for c in results if c.status == "FAIL"]
    lines = [f"# Data-QA report {now:%Y-%m-%d}", "",
             f"Generated {now:%Y-%m-%d %H:%M} UTC by the data-QA agent ({model}) because "
             f"`jobs/validate.py` reported {len(failed)} failed check(s). The agent only "
             "proposes; nothing in the database was changed.", "",
             "## Failed checks", "", "| check | count | detail |", "|---|---|---|"]
    lines += [f"| {c.name} | {c.count} | {c.detail.replace('|', '/')} |" for c in failed]
    if error:
        lines += ["", f"**The agent did not return a usable answer:** {error}", ""]
    if out is not None:
        if out.explanations:
            lines += ["", "## Explanations", ""]
            for e in out.explanations:
                lines += [f"### {e.check}", "", e.summary, "", "Likely causes:"]
                lines += [f"- {x}" for x in e.likely_causes]
                lines += ["", "Suggested actions:"] + [f"- {x}" for x in e.suggested_actions]
                lines.append("")
        done = {(a["source"], a["alias"]) for a in applied}
        if applied:
            lines += ["", "## Aliases auto-applied (confidence >= 0.95)", "",
                      "Added to `config/teams.yaml` and logged in "
                      "`reports/qa/applied_aliases.jsonl`. Revert the line if any is wrong.", "",
                      "| source | league | name | team_id | confidence | reasoning |",
                      "|---|---|---|---|---|---|"]
            lines += [f"| {a['source']} | {a['league']} | {a['alias']} | {a['team_id']} | "
                      f"{a['confidence']:.2f} | {a['reasoning']} |" for a in applied]
        pending = [a for a in out.aliases if (a.source, a.alias) not in done]
        if pending:
            lines += ["", "## Alias proposals waiting for you", "",
                      "Not applied. To accept one, add the alias under the team in "
                      "`config/teams.yaml` (key = source), then re-run the ingest.", "",
                      "| source | league | name | proposed team_id | confidence | reasoning |",
                      "|---|---|---|---|---|---|"]
            lines += [f"| {a.source} | {a.league} | {a.alias} | {a.team_id or '(none)'} | "
                      f"{a.confidence:.2f} | {a.reasoning} |" for a in pending]
    lines += ["", f"LLM cost for this report: "
              f"{'n/a' if cost is None else f'${cost:.4f}'}.", ""]
    return "\n".join(lines)


def failure_signature(results) -> str:
    failed = sorted((c.name, c.count, json.dumps([list(map(str, r)) for r in c.rows]))
                    for c in results if c.status == "FAIL")
    return hashlib.sha256(json.dumps(failed).encode()).hexdigest()[:20]


def run(results, llm: LLM | None = None, now: datetime | None = None,
        teams_path: Path = TEAMS_YAML, qa_dir: Path = QA_DIR,
        auto_apply: bool = True, force: bool = False, state=None) -> Path | None:
    """Run only when a check failed. Returns the report path (None if nothing was written)."""
    if not any(c.status == "FAIL" for c in results):
        print("data-QA: no failed checks; nothing to do")
        return None
    now = now or datetime.now(UTC)
    if state is None:
        from oddsmaker.db.state import FileState

        state = FileState(qa_dir)
    sig_key = "last_failures"
    sig = failure_signature(results)
    last = state.get(sig_key)
    if not force and last:
        if last.get("signature") == sig:
            print(f"data-QA: same failures as the {last.get('report')} report; not re-run "
                  "(use --force to re-run)")
            return None
    teams = load_team_config(teams_path)
    prompt, payload = build_prompt(results, teams)
    llm = llm or get_llm()
    out, error, applied = None, None, []
    if not llm.ensure_budget(len(prompt) // 3 + 8000):
        error = "daily LLM token budget too low on every model"
    try:
        if error:
            raise LLMError(error)
        out = llm.ask(AGENT, SYSTEM, prompt, QAOutput,
                      check=lambda o: check_output(o, payload, teams)).value
    except LLMError as exc:
        error = str(exc)
    if out is not None and auto_apply:
        applied = apply_aliases(out, teams_path, now, qa_dir / "applied_aliases.jsonl")
    qa_dir.mkdir(parents=True, exist_ok=True)
    path = qa_dir / f"{now:%Y-%m-%d}.md"
    path.write_text(render_report(now, results, out, applied, error, llm.total_cost(),
                                  llm.model), encoding="utf-8")
    if out is not None:  # a failed agent run is retried next time
        state.set(sig_key, {"signature": sig, "report": path.name}, now)
    print(f"data-QA: report written to {path} ({len(applied)} alias(es) auto-applied)")
    return path


def main(argv: list[str] | None = None) -> None:
    from oddsmaker.db.session import get_engine
    from oddsmaker.jobs.validate import run_all

    parser = argparse.ArgumentParser(description="Data-QA agent (runs only on failed checks).")
    parser.add_argument("--database-url")
    parser.add_argument("--no-apply", action="store_true",
                        help="propose only; never edit config/teams.yaml")
    parser.add_argument("--force", action="store_true", help="re-run on unchanged failures")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    run(run_all(get_engine(args.database_url)), auto_apply=not args.no_apply, force=args.force)


if __name__ == "__main__":
    main()
