"""Price upcoming matches: features -> model -> blend -> value bets -> predictions + picks.

Run: python -m oddsmaker.jobs.price_upcoming [--days 10] [--leagues EPL ..] [--dry-run]

Pricing rules are frozen (docs/TODO.md; v1 2026-11-16, v2 = MIN_EV 1% 2026-12-04) and come from
config/pricing.yaml:
- p_model: config `p_model` (elo_dc_avg = mean of Elo and Dixon-Coles goals), fit per league on
  finished matches before now.
- p_sharp: devigged (config `devig`, Shin) Pinnacle from The Odds API; when Pinnacle is missing,
  the Kalshi midpoint (devigged the same way; with no margin that is a plain normalisation).
- p_final = w * p_model + (1 - w) * p_sharp, with config `w` (currently 0, so p_final = p_sharp).
  A match without a sharp price is not priced (it could never be a bet) and is logged.
- Best price: the highest decimal price per outcome among the Indiana books in
  config/bookmakers.yaml, from the match's most recent Odds API pull. Pinnacle and Kalshi are
  never a "best price".
- Display (fair odds): p_sharp is the latest sharp price in that order, whatever its age; its
  source and taken_at are stored on the prediction (sharp_source, sharp_taken_at) so the site
  can show "as of".
- Value-bet decisions (exception to the freeze, user decision 2026-11-19, see
  reports/pricing_notes.md): each outcome's book price is judged only by a sharp price taken
  within 2 h of it: Pinnacle first, else a Kalshi midpoint within 2 h with all spreads <= 6 cents,
  else no pick for that outcome ('no_fresh_sharp'). With that sharp price:
  p_final_dec = w * p_model + (1 - w) * p_sharp_dec, EV = p_final_dec * price - 1, 'bet' when
  EV >= min_ev and |p_final_dec - p_sharp_dec| <= max_gap, stake = quarter Kelly capped at 2%.
- News holds (exception 2, user decision 2026-11-19, pricing/news_hold.py): a 'bet' outcome
  whose deciding sharp price is older than a key-player news event for its match (status change
  or omission from a confirmed lineup) becomes 'news_hold' instead: no pick, and a news_holds
  row records why. It stands again once a newer sharp price judges it. Holds only remove bets.
- MIN_EV comes from config/pricing.yaml (user decision 2026-11-19); a different MIN_EV in .env
  is ignored with a warning. Rules versions (user decision 2026-12-04): v1 = 3% (frozen
  2026-11-16), v2 = 1% (frozen 2026-12-04); each pick stores its rules_version.
- The Elo and Dixon-Coles probabilities averaged into p_model are stored too (p_elo_*, p_dc_*,
  user-approved 2026-11-28) for the site's "Why this price"; they are not inputs to anything.
- Appended to predictions (append-only) with model_version and created_at; each 'bet' outcome
  becomes a pick. A match whose latest prediction has the same model_version, probabilities
  (p_model to 4 dp, p_sharp to 6 dp) and sharp snapshot time is skipped, so re-running is
  idempotent.
"""

from __future__ import annotations

import argparse
import logging
from collections import Counter
from datetime import UTC, datetime

import numpy as np
import pandas as pd
from sqlalchemy import select

from oddsmaker.config import LEAGUES, get_settings
from oddsmaker.db.append_only import insert_predictions
from oddsmaker.db.models import Match, Pick, Prediction
from oddsmaker.features.live import (
    best_prices,
    decision_sharp,
    league_model_probabilities,
    load_live_snapshots,
    sharp_probabilities,
)
from oddsmaker.ingest.odds_api import load_bookmakers
from oddsmaker.pricing import news_hold
from oddsmaker.pricing.odds import decimal_to_american, fair_american, format_american
from oddsmaker.pricing.params import LEGACY_RULES_VERSION, load_pricing_params
from oddsmaker.pricing.value import (
    BET,
    classify_value,
    expected_value,
    stake_fraction,
)
from oddsmaker.pricing.value import blend as blend_probs

log = logging.getLogger(__name__)

OUTCOMES = ("H", "D", "A")


def sharp_order(sharp_book: str) -> tuple[tuple[str, str], ...]:
    """CLAUDE.md: devigged Pinnacle, falling back to the Kalshi midpoint."""
    return (("odds_api", sharp_book), ("kalshi", "kalshi"))


def w_from_version(version: str) -> float:
    """The blend weight recorded in a model_version ('...:w=0.25' -> 0.25)."""
    tail = version.rsplit(":w=", 1)
    if len(tail) != 2:
        raise ValueError(f"model_version {version!r} has no ':w=' part")
    return float(tail[1])


def model_version(params, versions: dict[str, str]) -> str:
    """Includes w, so a refit weight starts a new version instead of being skipped as unchanged,
    and the pricing rules version (v2 onward), so a new MIN_EV re-prices every match at once.
    The ':w=' part stays last (w_from_version)."""
    parts = "+".join(versions[c] for c in sorted(versions))
    rules = "" if params.rules_version == LEGACY_RULES_VERSION else f":rules={params.rules_version}"
    return f"{params.model_version}:{params.p_model}({parts}){rules}:w={params.w:g}"


NO_FRESH_SHARP = "no_fresh_sharp"
COMPONENT_COLUMNS = {"elo": "p_elo", "dc_goals": "p_dc"}  # ModelOutput.parts key -> column


def component_columns(parts: dict[str, tuple]) -> dict[str, float]:
    """Prediction columns for the component models (display only: they change no probability,
    pick or skip decision). Components the configured p_model does not use stay NULL."""
    out = {}
    for comp, col in COMPONENT_COLUMNS.items():
        if comp in parts:
            out.update({f"{col}_{o}": float(v) for o, v in zip("hda", parts[comp], strict=True)})
    return out


def price_matches(model: dict[int, tuple], sharp: pd.DataFrame, prices: pd.DataFrame, params,
                  snaps: pd.DataFrame | None = None,
                  order: tuple[tuple[str, str], ...] = sharp_order("pinnacle"),
                  events: dict[int, list] | None = None) -> pd.DataFrame:
    """One row per priced match: display probabilities (latest sharp), best prices, and per
    outcome the decision EV, flag, stake and the sharp source that judged the price.

    ``events``: key-player news per match (pricing.news_hold.news_events). A 'bet' whose deciding
    sharp price predates one of them is flagged 'news_hold'; ``held_<o>`` lists the events."""
    if sharp.empty:
        return pd.DataFrame()
    f = sharp[sharp["match_id"].isin(model.keys())].merge(prices, on="match_id", how="left")
    if f.empty:
        return f
    snaps = snaps if snaps is not None else pd.DataFrame()
    events = events or {}
    p_model = np.array([model[m] for m in f["match_id"]])
    p_sharp = f[["ps_h", "ps_d", "ps_a"]].to_numpy()
    p_final = blend_probs(p_model, p_sharp, params.w)
    for i, o in enumerate("hda"):
        f[f"pm_{o}"], f[f"pf_{o}"] = p_model[:, i], p_final[:, i]
    for i, o in enumerate("hda"):
        evs, flags, stakes, srcs, dtaken, dps, held = [], [], [], [], [], [], []
        for j, r in enumerate(f.to_dict("records")):
            price = r.get(f"price_{o}")
            if price is None or pd.isna(price):
                evs.append(np.nan), flags.append("no_price"), stakes.append(0.0)
                srcs.append(None), dtaken.append(None), dps.append(np.nan), held.append([])
                continue
            ds = decision_sharp(snaps, r["match_id"], r.get(f"taken_{o}"), params.devig, order)
            if ds is None:
                evs.append(np.nan), flags.append(NO_FRESH_SHARP), stakes.append(0.0)
                srcs.append(None), dtaken.append(None), dps.append(np.nan), held.append([])
                continue
            pf = blend_probs(p_model[j], np.array(ds.probs), params.w)[i]
            ev = expected_value(pf, price)
            evs.append(ev)
            flag = classify_value(ev, pf, ds.probs[i], params.min_ev, params.max_gap)
            hit = news_hold.events_after(events.get(r["match_id"], []), ds.taken_at)
            if flag == BET and hit:
                flag = news_hold.NEWS_HOLD
            flags.append(flag)
            held.append(hit if flag == news_hold.NEWS_HOLD else [])
            stakes.append(stake_fraction(pf, price))
            srcs.append(ds.source), dtaken.append(ds.taken_at), dps.append(ds.probs[i])
        f[f"ev_{o}"], f[f"flag_{o}"], f[f"stake_{o}"] = evs, flags, stakes
        f[f"dsrc_{o}"], f[f"dtaken_{o}"], f[f"dps_{o}"] = srcs, dtaken, dps
        f[f"held_{o}"] = held
    return f


def latest_prediction(session, match_id: int) -> Prediction | None:
    q = (select(Prediction).where(Prediction.match_id == match_id)
         .order_by(Prediction.created_at.desc(), Prediction.id.desc()).limit(1))
    return session.scalars(q).first()


def prev_pick_outcomes(session, prev: Prediction | None) -> set[str]:
    if prev is None:
        return set()
    return set(session.scalars(select(Pick.outcome).where(Pick.prediction_id == prev.id)))


def same_prediction(prev: Prediction | None, version: str, row,
                    prev_picks: set[str] | None = None) -> bool:
    """True when nothing worth recording changed: same version, probabilities, display sharp
    snapshot, and the same value-bet outcomes as the picks stored with the previous prediction
    (a fresh decision sharp can create a bet while the display price stays the same)."""
    if prev is None or prev.model_version != version or prev.p_sharp_h is None:
        return False
    bets_now = {out for o, out in zip("hda", OUTCOMES, strict=True) if row[f"flag_{o}"] == BET}
    if bets_now != (prev_picks or set()):
        return False
    if prev.sharp_taken_at is None or prev.sharp_taken_at != pd.Timestamp(
            row["sharp_taken_at"]).to_pydatetime():
        return False  # a newer sharp snapshot: record it so "as of" stays current
    cur_m = [round(row[f"pm_{o}"], 4) for o in "hda"]
    cur_s = [round(row[f"ps_{o}"], 6) for o in "hda"]
    old_m = [round(v, 4) for v in (prev.p_model_h, prev.p_model_d, prev.p_model_a)]
    old_s = [round(v, 6) for v in (prev.p_sharp_h, prev.p_sharp_d, prev.p_sharp_a)]
    return cur_m == old_m and cur_s == old_s


def _fmt_price(decimal) -> str:
    if decimal is None or (isinstance(decimal, float) and np.isnan(decimal)):
        return "  -  "
    return format_american(decimal_to_american(float(decimal)))


def format_table(priced: pd.DataFrame, matches: dict[int, Match]) -> str:
    lines = [f"{'kickoff (UTC)':<16} {'match':<44} {'sharp':<17} "
             f"{'fair H/D/A':<17} {'best H/D/A (book)':<44} EV H/D/A"]
    for r in priced.sort_values("match_id").itertuples(index=False):
        m = matches[r.match_id]
        fair = "/".join(format_american(fair_american(getattr(r, f"pf_{o}"))) for o in "hda")
        best = "/".join(f"{_fmt_price(getattr(r, f'price_{o}'))}({getattr(r, f'book_{o}')})"
                        if isinstance(getattr(r, f"book_{o}"), str) else "-" for o in "hda")
        evs = "/".join("-" if np.isnan(getattr(r, f"ev_{o}")) else
                       f"{getattr(r, f'ev_{o}'):+.1%}" + ("*" if getattr(r, f"flag_{o}") == BET
                                                          else "")
                       for o in "hda")
        lines.append(f"{m.kickoff_utc:%Y-%m-%d %H:%M} {m.home_id + ' v ' + m.away_id:<44} "
                     f"{r.sharp_source:<17} {fair:<17} {best:<44} {evs}")
    lines.append("* = value bet (EV >= MIN_EV and within the sharp gap); EV is judged against a "
                 "sharp price taken within 2 h of the book price, '-' = none")
    return "\n".join(lines)


def run(days: int = 10, leagues: list[str] | None = None, dry_run: bool = False, engine=None,
        now: datetime | None = None) -> dict:
    from oddsmaker.db.schema import create_all
    from oddsmaker.db.session import get_engine, session_scope

    leagues = leagues or list(LEAGUES)
    now = now or datetime.now(UTC)
    cutoff = pd.Timestamp(now)
    params = load_pricing_params()
    env_min_ev = get_settings().min_ev
    if abs(env_min_ev - params.min_ev) > 1e-12:
        log.warning("MIN_EV in .env (%s) differs from config/pricing.yaml (%s); using the "
                    "fitted, frozen pricing.yaml value", env_min_ev, params.min_ev)
    bookmakers = load_bookmakers()
    engine = engine or get_engine()
    create_all(engine)
    stats = Counter()

    model: dict[int, tuple] = {}
    parts: dict[int, dict[str, tuple]] = {}  # component probabilities, stored for display only
    versions: dict[str, str] = {}
    for lg in leagues:
        out = league_model_probabilities(engine, lg, cutoff, pd.Timedelta(days=days),
                                         params.p_model)
        model.update(out.probs)
        parts.update(out.parts)
        versions.update(out.versions)
        log.info("%s: %d upcoming matches modelled (trained on %d matches)", lg, len(out.probs),
                 out.n_train)
    stats["modelled"] = len(model)
    if not model:
        print("no upcoming matches to price (run ingest.fixtures first)")
        return dict(stats)
    version = model_version(params, versions)

    snaps = load_live_snapshots(engine, list(model), cutoff)
    sharp = sharp_probabilities(snaps, params.devig, sharp_order(bookmakers.sharp))
    prices = best_prices(snaps, bookmakers.books)
    with session_scope(engine) as s:
        events = news_hold.news_events(s, list(model), now)
    priced = price_matches(model, sharp, prices, params, snaps, sharp_order(bookmakers.sharp),
                           events)
    stats["priced"] = len(priced)
    stats["no_sharp_price"] = len(model) - len(priced)
    if len(priced):
        stats.update(Counter(f"sharp={s}" for s in priced["sharp_source"]))

    with session_scope(engine) as s:
        matches = {m.id: m for m in s.scalars(select(Match).where(Match.id.in_(list(model))))}
        if len(priced):
            print(format_table(priced, matches))
        new_preds, pick_rows, hold_rows = [], [], []
        for r in priced.to_dict("records"):
            prev = latest_prediction(s, r["match_id"])
            held = {out: r[f"held_{o}"] for o, out in zip("hda", OUTCOMES, strict=True)
                    if r[f"flag_{o}"] == news_hold.NEWS_HOLD}
            held_sharp = {out: (r[f"dsrc_{o}"], r[f"dtaken_{o}"])
                          for o, out in zip("hda", OUTCOMES, strict=True)}
            stats["outcomes_news_hold"] += len(held)
            if same_prediction(prev, version, r, prev_pick_outcomes(s, prev)):
                stats["unchanged"] += 1
                if held:
                    hold_rows.append((prev, r["match_id"], held, held_sharp))
                continue
            pred = Prediction(
                match_id=r["match_id"], created_at=now, model_version=version,
                p_model_h=r["pm_h"], p_model_d=r["pm_d"], p_model_a=r["pm_a"],
                p_sharp_h=r["ps_h"], p_sharp_d=r["ps_d"], p_sharp_a=r["ps_a"],
                p_final_h=r["pf_h"], p_final_d=r["pf_d"], p_final_a=r["pf_a"],
                sharp_source=r["sharp_source"],
                sharp_taken_at=pd.Timestamp(r["sharp_taken_at"]).to_pydatetime(),
                **component_columns(parts.get(r["match_id"], {})))
            new_preds.append(pred)
            if held:
                hold_rows.append((pred, r["match_id"], held, held_sharp))
            for o, out in zip("hda", OUTCOMES, strict=True):
                if r[f"flag_{o}"] == BET:
                    pick_rows.append(dict(
                        pred=pred, outcome=out, bookmaker=r[f"book_{o}"],
                        price=float(r[f"price_{o}"]), ev=float(r[f"ev_{o}"]),
                        stake_frac=float(r[f"stake_{o}"]), sharp_source=r[f"dsrc_{o}"],
                        sharp_taken_at=pd.Timestamp(r[f"dtaken_{o}"]).to_pydatetime(),
                        p_sharp=float(r[f"dps_{o}"]), rules_version=params.rules_version))
                elif r[f"flag_{o}"] == "check_news":
                    stats["check_news"] += 1
                elif r[f"flag_{o}"] == NO_FRESH_SHARP:
                    stats["outcomes_no_fresh_sharp"] += 1
        stats["new_predictions"] = len(new_preds)
        stats["new_picks"] = len(pick_rows)
        if not dry_run:
            insert_predictions(s, new_preds)
            s.add_all([Pick(prediction_id=k.pop("pred").id, **k) for k in pick_rows])
            s.flush()
            for pred, mid, held, held_sharp in hold_rows:
                stats["holds_stored"] += news_hold.record_holds(s, pred.id, mid, held,
                                                                held_sharp, now)
            stats["holds_released"] = news_hold.release_holds(s, now, bookmakers.sharp)
    print(f"{'[dry-run] ' if dry_run else ''}price_upcoming ({version}, w={params.w}, "
          f"min_ev={params.min_ev}, rules {params.rules_version}): {dict(stats)}")
    return dict(stats)


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Price upcoming matches and flag value bets.")
    parser.add_argument("--days", type=int, default=10)
    parser.add_argument("--leagues", nargs="*", default=list(LEAGUES), choices=list(LEAGUES))
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    run(args.days, args.leagues, args.dry_run)


if __name__ == "__main__":
    main()
