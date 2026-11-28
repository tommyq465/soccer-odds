"""Entry point for the scheduled workflows: run one pipeline's steps in order.

Run: python -m oddsmaker.jobs.run daily|early|tick|settle|weekly [--leagues EPL ..] [--dry-run]

Pipelines (docs/schedule.md has triggers, credits, tokens and minutes):
- daily:  fixtures (yesterday's results + the next 10 days) -> FPL injuries -> Kalshi ->
          team news (matches in the next 36 h) -> validate --strict (data-QA agent on FAIL)
- early:  Odds API opening pull (mode early: leagues with an unpriced kickoff within 72 h)
          -> price_upcoming
- tick:   lineups -> Odds API pre-close pull for the gate's leagues -> Kalshi -> price_upcoming
          (news holds read the team-news records already stored; no LLM call)
- settle: fixtures (results) -> settle picks + CLV -> refit models
- weekly: review agent (reports/weekly/<date>.md)
football-data.co.uk is in none of them (its terms; history refreshes stay manual).

Every step is idempotent (upserts, change-only inserts, dedupe), so a failed run can simply be
re-run. A failing step is logged and the next steps still run (one broken source must not stop
the rest); the process then exits 1, which makes the workflow open a GitHub issue. The time of
each pipeline's last successful run is kept in job_state (`last_run:<pipeline>`).
"""

from __future__ import annotations

import argparse
import logging
import sys
import time
import traceback
from collections.abc import Callable
from datetime import UTC, datetime

from oddsmaker.config import LEAGUES, require_production_db

log = logging.getLogger("oddsmaker.jobs.run")


def _validate_strict(dry_run: bool) -> dict:
    """validate --strict --qa: a new FAIL raises (so the run fails and an issue opens). FAILs
    already tracked in docs/TODO.md (validate.is_known_failure) are printed but do not fail."""
    from oddsmaker.agents import data_qa
    from oddsmaker.db.session import get_engine
    from oddsmaker.db.state import DbState
    from oddsmaker.jobs.validate import format_report, is_known_failure, run_all

    engine = get_engine()
    results = run_all(engine)
    print(format_report(results))
    known = [c.name for c in results if is_known_failure(c)]
    if known:
        print(f"known, tracked failures (no issue): {known}")
    failed = [c.name for c in results if c.status == "FAIL" and c.name not in known]
    if failed and not dry_run:
        data_qa.run([c for c in results if c.name not in known], state=DbState(engine))
    if failed:
        raise RuntimeError(f"validation FAILED: {failed}")
    return {"checks": len(results), "warn": sum(c.status == "WARN" for c in results)}


def steps_for(pipeline: str, leagues: list[str], dry_run: bool) -> list[tuple[str, Callable]]:
    from oddsmaker.ingest import fixtures, fpl_injuries, kalshi, lineups, odds_api

    all_leagues = list(LEAGUES)
    if pipeline == "daily":
        from oddsmaker.agents import team_news

        return [
            ("fixtures", lambda: fixtures.ingest(days=10, dry_run=dry_run)),
            ("fpl_injuries", lambda: fpl_injuries.ingest(dry_run=dry_run)),
            ("kalshi", lambda: kalshi.ingest(dry_run=dry_run)),
            ("team_news", lambda: team_news.run(hours=36, dry_run=dry_run)),
            ("validate", lambda: _validate_strict(dry_run)),
        ]
    if pipeline == "early":
        from oddsmaker.jobs import price_upcoming

        return [
            ("odds_api_early", lambda: odds_api.ingest("early", leagues or all_leagues,
                                                       dry_run=dry_run)),
            ("price_upcoming", lambda: price_upcoming.run(dry_run=dry_run)),
        ]
    if pipeline == "tick":
        from oddsmaker.jobs import price_upcoming

        if not leagues:
            raise SystemExit("tick needs --leagues (from the gate)")
        return [
            ("lineups", lambda: lineups.ingest(hours_ahead=1.5, dry_run=dry_run)),
            ("odds_api_pre_close", lambda: odds_api.ingest("pre_close", leagues,
                                                           dry_run=dry_run)),
            ("kalshi", lambda: kalshi.ingest(leagues, dry_run=dry_run)),
            ("price_upcoming", lambda: price_upcoming.run(dry_run=dry_run)),
        ]
    if pipeline == "settle":
        from oddsmaker.jobs import refit, settle

        return [
            ("fixtures", lambda: fixtures.ingest(days=2, dry_run=dry_run)),
            ("settle", lambda: settle.run(dry_run=dry_run)),
            ("refit", lambda: refit.run(dry_run=dry_run)),
        ]
    if pipeline == "weekly":
        from oddsmaker.agents import review

        return [("review", lambda: review.run(days=7))] if not dry_run else []
    raise ValueError(pipeline)


PIPELINES = ("daily", "early", "tick", "settle", "weekly")


def run(pipeline: str, leagues: list[str] | None = None, dry_run: bool = False) -> int:
    require_production_db()
    started = datetime.now(UTC)
    failures = []
    for name, step in steps_for(pipeline, leagues or [], dry_run):
        t0 = time.monotonic()
        print(f"::group::{pipeline} / {name}", flush=True)
        try:
            out = step()
            if isinstance(out, dict) and out.get("refused"):
                raise RuntimeError(f"Odds API call refused by the credit guard: {out['refused']}")
            log.info("%s / %s done in %.0fs: %s", pipeline, name, time.monotonic() - t0,
                     out if isinstance(out, dict) else "")
        except (Exception, SystemExit) as exc:  # noqa: BLE001 - keep going, report at the end
            failures.append(name)
            log.error("%s / %s FAILED after %.0fs: %s: %s", pipeline, name,
                      time.monotonic() - t0, type(exc).__name__, exc)
            traceback.print_exc()
        finally:
            print("::endgroup::", flush=True)
    if failures:
        print(f"::error::{pipeline}: failed steps: {', '.join(failures)}")
        return 1
    if not dry_run:
        from oddsmaker.db.session import get_engine
        from oddsmaker.db.state import DbState

        DbState(get_engine()).set(f"last_run:{pipeline}", started.isoformat(), started)
    print(f"{pipeline}: all steps succeeded")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run a scheduled pipeline.")
    parser.add_argument("pipeline", choices=PIPELINES)
    parser.add_argument("--leagues", nargs="*", default=[], choices=list(LEAGUES))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    return run(args.pipeline, args.leagues, args.dry_run)


if __name__ == "__main__":
    sys.exit(main())
