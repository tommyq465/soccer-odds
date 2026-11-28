"""Review agent: weekly report and one price-grounded sentence per current value bet.

Run: python -m oddsmaker.agents.review [--days 7]

- Deterministic code computes everything from the database (live results only; the frozen
  backtest is never mixed in): picks made, settled picks with flat and Kelly-staked ROI, mean
  CLV, news holds, the biggest misses (finished matches whose pre-kickoff fair probabilities had
  the worst RPS), and the current value bets with book price, fair price, edge and line movement.
- The LLM receives those figures as pre-formatted strings and writes a short summary plus one
  sentence per current value bet. Every number in its output must appear in its input; each
  sentence must quote that bet's book price, fair price and edge; when no value bet was made
  the summary must say so plainly. Any violation is sent back and retried.
- The report (reports/weekly/<date>.md) is assembled deterministically: tables from the
  computed figures, the agent's text in clearly labelled sections. If the agent fails, the
  report is still written without its text.

With w = 0 the fair price is the devigged sharp price, so the review explains prices; the model
does not move them. Never used for backtests.
"""

from __future__ import annotations

import argparse
import json
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from oddsmaker.agents.llm import LLM, LLMError, get_llm, ungrounded_numbers
from oddsmaker.backtest.metrics import outcome_index, rps
from oddsmaker.config import REPO_ROOT
from oddsmaker.db.models import (
    Match,
    NewsHold,
    OddsSnapshot,
    Pick,
    PickExplanation,
    Prediction,
    Team,
)
from oddsmaker.pricing.devig import devig
from oddsmaker.pricing.news_hold import current_bets
from oddsmaker.pricing.odds import decimal_to_american, fair_american, format_american

log = logging.getLogger(__name__)

AGENT = "review"
WEEKLY_DIR = REPO_ROOT / "reports" / "weekly"
LIVE_SINCE = "2026-11-16"  # pricing rules frozen; live results are the out-of-sample test
OUTCOME_NAME = {"H": "home win", "D": "draw", "A": "away win"}
SIDE = {"H": "home", "D": "draw", "A": "away"}


def american(decimal: float) -> str:
    return format_american(decimal_to_american(float(decimal)))


def pct(x: float) -> str:
    return f"{x * 100:+.1f}%"


def _w(version: str) -> float:
    from oddsmaker.jobs.price_upcoming import w_from_version

    return w_from_version(version)


# --- figures ---------------------------------------------------------------------------------

@dataclass
class Figures:
    payload: dict  # what the LLM sees (strings)
    bets: list[dict]  # current standing value bets (for the report and the check)
    held: list[dict]
    no_value_bets: bool


def _names(session: Session) -> dict[str, str]:
    return {t.id: t.name for t in session.scalars(select(Team))}


def _label(m: Match, names: dict[str, str]) -> str:
    return f"{names.get(m.home_id, m.home_id)} v {names.get(m.away_id, m.away_id)}"


def week_picks(session: Session, start: datetime, end: datetime) -> list[tuple[Pick, Prediction]]:
    """Distinct (match, outcome) picks first made in [start, end): the earliest pick of each."""
    q = (select(Pick, Prediction).join(Prediction, Pick.prediction_id == Prediction.id)
         .where(Prediction.created_at >= start, Prediction.created_at < end)
         .order_by(Prediction.created_at, Pick.id))
    first: dict[tuple[int, str], tuple[Pick, Prediction]] = {}
    for pick, pred in session.execute(q):
        first.setdefault((pred.match_id, pick.outcome), (pick, pred))
    return list(first.values())


def settled_summary(picks: list[tuple[Pick, Prediction]]) -> dict:
    settled = [(p, pr) for p, pr in picks if p.result in ("win", "loss")]
    out = {"settled": str(len(settled)),
           "unsettled": str(sum(1 for p, _ in picks if p.result is None))}
    if settled:
        profit = [p.price - 1.0 if p.result == "win" else -1.0 for p, _ in settled]
        stake = [p.stake_frac for p, _ in settled]
        out["wins"] = str(sum(1 for p, _ in settled if p.result == "win"))
        out["flat_roi"] = pct(sum(profit) / len(profit))
        if sum(stake) > 0:
            out["kelly_roi"] = pct(sum(s * x for s, x in zip(stake, profit, strict=True))
                                   / sum(stake))
    clv = [p.clv for p, _ in picks if p.clv is not None]
    if clv:
        out["mean_clv"] = pct(float(np.mean(clv)))
        out["clv_n"] = str(len(clv))
    return out


def biggest_misses(session: Session, start: datetime, end: datetime, names, k: int = 3
                   ) -> list[dict]:
    """Finished matches in the window whose last pre-kickoff fair probabilities scored worst."""
    rows = []
    for m in session.scalars(select(Match).where(
            Match.status == "finished", Match.kickoff_utc >= start, Match.kickoff_utc < end,
            Match.home_goals.is_not(None))):
        pred = session.scalars(select(Prediction).where(
            Prediction.match_id == m.id, Prediction.created_at < m.kickoff_utc)
            .order_by(Prediction.created_at.desc(), Prediction.id.desc()).limit(1)).first()
        if pred is None:
            continue
        p = np.array([[pred.p_final_h, pred.p_final_d, pred.p_final_a]])
        y = outcome_index(np.array([m.home_goals]), np.array([m.away_goals]))
        result = "HDA"[int(y[0])]
        rows.append({"match": _label(m, names), "score": f"{m.home_goals}-{m.away_goals}",
                     "result": OUTCOME_NAME[result],
                     "fair_prob_of_result": f"{p[0, int(y[0])] * 100:.0f}%",
                     "fair_price_of_result": format_american(fair_american(p[0, int(y[0])])),
                     "rps": f"{float(rps(p, y)[0]):.3f}"})
    return sorted(rows, key=lambda r: -float(r["rps"]))[:k]


def _outcome_price_history(session: Session, match_id: int, source: str, book: str,
                           now: datetime) -> list[tuple[datetime, float, float, float]]:
    q = (select(OddsSnapshot.taken_at, OddsSnapshot.home, OddsSnapshot.draw, OddsSnapshot.away)
         .where(OddsSnapshot.match_id == match_id, OddsSnapshot.source == source,
                OddsSnapshot.bookmaker == book, OddsSnapshot.taken_at <= now,
                OddsSnapshot.kind.in_(("opening", "pre_close")))
         .order_by(OddsSnapshot.taken_at))
    return [tuple(r) for r in session.execute(q)]


def line_movement(session: Session, pick: Pick, match_id: int, now: datetime,
                  sharp_book: str = "pinnacle", method: str = "shin") -> dict:
    i = "HDA".index(pick.outcome)
    out = {}
    book = _outcome_price_history(session, match_id, "odds_api", pick.bookmaker, now)
    if book:
        out["book_first_price"], out["book_latest_price"] = (american(book[0][1 + i]),
                                                             american(book[-1][1 + i]))
        out["book_first_seen"] = f"{book[0][0]:%a %d %b %H:%M} UTC"
    sharp = _outcome_price_history(session, match_id, "odds_api", sharp_book, now)
    if sharp:
        first = devig(np.array([sharp[0][1:]], dtype=float), method)[0][i]
        last = devig(np.array([sharp[-1][1:]], dtype=float), method)[0][i]
        out["sharp_fair_first"] = format_american(fair_american(first))
        out["sharp_fair_latest"] = format_american(fair_american(last))
    return out


def gather(session: Session, now: datetime, days: int = 7) -> Figures:
    names = _names(session)
    start = now - timedelta(days=days)
    picks = week_picks(session, start, now)
    holds = list(session.scalars(select(NewsHold).where(NewsHold.created_at >= start,
                                                        NewsHold.created_at < now)))
    n_matches_priced = len(set(session.scalars(select(Prediction.match_id).where(
        Prediction.created_at >= start, Prediction.created_at < now))))
    bets, held = [], []
    for b in current_bets(session, now):
        pk, pred, m = b.pick, b.prediction, b.match
        w = _w(pred.model_version)
        p_model = {"H": pred.p_model_h, "D": pred.p_model_d, "A": pred.p_model_a}[pk.outcome]
        p_sharp = pk.p_sharp if pk.p_sharp is not None else \
            {"H": pred.p_final_h, "D": pred.p_final_d, "A": pred.p_final_a}[pk.outcome]
        p_fair = w * p_model + (1 - w) * p_sharp
        row = {"pick_id": pk.id, "match": _label(m, names), "league": m.league,
               "kickoff": f"{m.kickoff_utc:%a %d %b %H:%M} UTC",
               "bet": OUTCOME_NAME[pk.outcome] if pk.outcome == "D" else
               f"{names.get(m.home_id if pk.outcome == 'H' else m.away_id)} to win",
               "bookmaker": pk.bookmaker, "book_price": american(pk.price),
               "fair_price": format_american(fair_american(p_fair)),
               "edge": pct(pk.ev), "sharp_source": pk.sharp_source or pred.sharp_source or "",
               **line_movement(session, pk, m.id, now)}
        if b.held_by:
            # No player names or details: this report is committed to the public repo, and
            # team-news facts (Sports Mole) stay on the private site (docs/sources.md,
            # "Website display"; free-tier-guard, Phase 8). The site shows the player, credited.
            row["held_because"] = "; ".join(sorted({f"key-player news ({e.trigger})"
                                                    for e in b.held_by}))
            held.append(row)
        else:
            bets.append(row)
    payload = {
        "period": f"{start:%Y-%m-%d} to {now:%Y-%m-%d}",
        "note": f"Live results only (out-of-sample since {LIVE_SINCE}); w = 0, so fair prices "
                "are devigged sharp prices and the model does not move them.",
        "matches_priced": str(n_matches_priced),
        "value_bets_made_this_week": str(len(picks)),
        "results": settled_summary(picks),
        "news_holds_this_week": str(len(holds)),
        "news_holds": [{"match_id": str(h.match_id), "trigger": h.trigger,
                        "outcomes": h.held_outcomes,
                        "released": "yes" if h.released_at else "no"} for h in holds[:10]],
        "biggest_misses": biggest_misses(session, start, now, names),
        "current_value_bets": bets,
        "current_bets_on_news_hold": held,
    }
    return Figures(payload, bets, held, no_value_bets=not picks)


# --- LLM -------------------------------------------------------------------------------------

class PickSentence(BaseModel):
    pick_id: int
    sentence: str


class ReviewOutput(BaseModel):
    summary: str
    pick_sentences: list[PickSentence]


SYSTEM = """You write the weekly review of a football fair-odds tool, for a reader who knows
betting basics. You receive this week's figures as JSON; every value is already formatted.

Write:
1. summary: 3-6 plain sentences on the week: how many matches were priced, how many value bets
   were made (if zero, say plainly "There were no value bets this week."), results and CLV if
   any picks were settled (otherwise say none are settled yet), news holds, and the biggest
   misses. Do not give betting advice or predictions.
2. pick_sentences: exactly one sentence per entry in current_value_bets (none if it is empty),
   with its pick_id. Each sentence must quote the bookmaker's price (book_price), our fair
   price (fair_price) and the edge (edge) exactly as given, and say how the line moved using
   the book_first/latest and sharp_fair_first/latest fields when present.

Use only numbers that appear in the JSON, copied exactly as written there (no new arithmetic,
no rounding, no counts you derived yourself). Write numbers as digits only when they appear in
the JSON; otherwise use words."""


def check_output(out: ReviewOutput, fig: Figures, source: str) -> list[str]:
    problems = []
    texts = [out.summary] + [s.sentence for s in out.pick_sentences]
    if bad := ungrounded_numbers("\n".join(texts), source):
        problems.append(f"numbers not in the input: {', '.join(bad)} (use only numbers "
                        "from the JSON, exactly as written)")
    want = {b["pick_id"] for b in fig.bets}
    got = [s.pick_id for s in out.pick_sentences]
    if set(got) != want or len(got) != len(set(got)):
        problems.append(f"pick_sentences must cover exactly pick_ids {sorted(want)} once each; "
                        f"got {got}")
    by_id = {b["pick_id"]: b for b in fig.bets}
    for s in out.pick_sentences:
        b = by_id.get(s.pick_id)
        if b is None:
            continue
        missing = [k for k in ("book_price", "fair_price", "edge") if b[k] not in s.sentence]
        if missing:
            problems.append(f"pick {s.pick_id}: sentence must quote "
                            + ", ".join(f"{k} {b[k]}" for k in missing))
    if fig.no_value_bets and "no value bets" not in out.summary.lower():
        problems.append('the summary must say plainly "There were no value bets this week."')
    return problems


# --- report ----------------------------------------------------------------------------------

def _table(rows: list[dict], cols: list[tuple[str, str]]) -> list[str]:
    out = ["| " + " | ".join(h for _, h in cols) + " |", "|" + "---|" * len(cols)]
    out += ["| " + " | ".join(str(r.get(k, "")) for k, _ in cols) + " |" for r in rows]
    return out


def render(now: datetime, fig: Figures, review: ReviewOutput | None, error: str | None,
           cost: float | None, model: str) -> str:
    p = fig.payload
    res = p["results"]
    sentences = {s.pick_id: s.sentence for s in review.pick_sentences} if review else {}
    lines = [f"# Weekly review {now:%Y-%m-%d}", "", f"Period: {p['period']}. {p['note']}", ""]
    if fig.no_value_bets:
        lines += ["**There were no value bets this week.**", ""]
    lines += ["## Summary", ""]
    if review:
        lines += [review.summary, "", "_Written by the review agent; every number in it was "
                  "checked against the figures below._"]
    else:
        lines += [f"_The review agent did not return a usable summary ({error})._"]
    lines += ["", "## Figures", "", "| figure | value |", "|---|---|",
              f"| matches priced | {p['matches_priced']} |",
              f"| value bets made (distinct match + outcome) | {p['value_bets_made_this_week']} |",
              f"| settled / unsettled | {res['settled']} / {res['unsettled']} |",
              f"| wins | {res.get('wins', '-')} |",
              f"| ROI, flat stakes | {res.get('flat_roi', '-')} |",
              f"| ROI, quarter-Kelly stakes | {res.get('kelly_roi', '-')} |",
              f"| mean CLV | {res.get('mean_clv', '-')} |",
              f"| news holds | {p['news_holds_this_week']} |", ""]
    lines += ["## Current value bets", ""]
    if fig.bets:
        rows = [{**b, "why": sentences.get(b["pick_id"], "")} for b in fig.bets]
        lines += _table(rows, [("kickoff", "kickoff"), ("match", "match"), ("bet", "bet"),
                               ("bookmaker", "book"), ("book_price", "price"),
                               ("fair_price", "fair"), ("edge", "edge"), ("why", "explanation")])
    else:
        lines.append("None right now.")
    if fig.held:
        lines += ["", "## Bets on news hold", ""]
        lines += _table(fig.held, [("match", "match"), ("bet", "bet"), ("book_price", "price"),
                                   ("edge", "edge"), ("held_because", "held because")])
    lines += ["", "## Biggest misses", ""]
    lines += (_table(p["biggest_misses"], [("match", "match"), ("score", "score"),
                                           ("result", "result"),
                                           ("fair_prob_of_result", "fair prob. of result"),
                                           ("rps", "RPS")])
              if p["biggest_misses"] else ["No finished matches with a prediction this week."])
    lines += ["", "21+ | 1-800-GAMBLER | For information only, not betting advice.", "",
              f"_LLM: {model}, cost {'n/a' if cost is None else f'${cost:.4f}'}._", ""]
    return "\n".join(lines)


def store_explanations(engine, review: ReviewOutput, fig: Figures, model: str,
                       now: datetime) -> int:
    """Append the checked per-pick sentences to pick_explanations (the site reads them there).

    Only sentences for this run's current value bets (not held ones) are stored; check_output
    has already verified their numbers against the figures."""
    from oddsmaker.db.session import session_scope

    allowed = {b["pick_id"] for b in fig.bets}
    rows = [PickExplanation(pick_id=s.pick_id, sentence=s.sentence.strip(), model=model[:64],
                            created_at=now)
            for s in review.pick_sentences if s.pick_id in allowed and s.sentence.strip()]
    if rows:
        with session_scope(engine) as s:
            s.add_all(rows)
    return len(rows)


def run(days: int = 7, engine=None, now: datetime | None = None, llm: LLM | None = None,
        out_dir: Path = WEEKLY_DIR) -> Path:
    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine, session_scope

    now = now or datetime.now(UTC)
    engine = engine or get_engine()
    create_all(engine)
    with session_scope(engine) as s:
        fig = gather(s, now, days)
    source = json.dumps(fig.payload, indent=1, ensure_ascii=False)
    llm = llm or get_llm(engine=engine)
    review, error = None, None
    if not llm.ensure_budget(len(source) // 3 + 8000):
        error = "daily LLM token budget too low on every model; report written without text"
        log.warning(error)
    try:
        if error:
            raise LLMError(error)
        review = llm.ask(AGENT, SYSTEM, source, ReviewOutput,
                         check=lambda o: check_output(o, fig, source)).value
    except LLMError as exc:
        error = str(exc)
        log.warning("review agent failed: %s", exc)
    if review:
        n = store_explanations(engine, review, fig, llm.model, now)
        print(f"review: stored {n} pick explanations for the site")
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{now:%Y-%m-%d}.md"
    path.write_text(render(now, fig, review, error, llm.total_cost(), llm.model),
                    encoding="utf-8")
    print(f"review: wrote {path} ({len(fig.bets)} current value bets, {len(fig.held)} held, "
          f"agent {'ok' if review else 'failed'})")
    return path


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Weekly review agent.")
    parser.add_argument("--days", type=int, default=7)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    run(args.days)


if __name__ == "__main__":
    main()
