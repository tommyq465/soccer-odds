"""My bets: the owner's log of bets actually placed, with edge, CLV and results worked out from
the database (pricing/my_bets.py). The one page that writes, and only to my_bets, through the
bets_writer role (docs/site.md, exception 2026-11-30). The whole page, reading included, needs
the passphrase in the app's secrets (owner decision 2026-11-30)."""

from __future__ import annotations

import hmac
import time
from datetime import UTC, datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

import pandas as pd
import streamlit as st
from sqlalchemy.exc import SQLAlchemyError

import betcharts
import betstore
import webchrome
import webdata
import webhtml
import webui
from oddsmaker.config import LEAGUES
from oddsmaker.pricing.my_bets import (
    MIN_CHART_BETS,
    ROLLING_CLV,
    Summary,
    band_breakdown,
    breakdown,
    parse_odds,
    profit_curve,
    rolling_clv,
    summarize,
)
from oddsmaker.pricing.odds import decimal_to_american, format_american

UNLOCK_KEY = "my_bets_unlocked"
FLASH_KEY = "my_bets_flash"
ALL_LEAGUES = "all"

webui.header("My bets", "Bets actually placed, with our fair odds when each was placed, the "
             "closing line and the result, all worked out from our database.")
fmt = webui.fmt()


def viewer_zone() -> ZoneInfo:
    """The browser's time zone for 'placed at' (kickoffs stay in UTC, as on every page)."""
    try:
        return ZoneInfo(st.context.timezone or "UTC")
    except (ZoneInfoNotFoundError, ValueError):
        return ZoneInfo("UTC")


tz = viewer_zone()
tz_name = datetime.now(tz).tzname() or "UTC"


eng = webui.bets_engine()
if eng is None:
    st.html(webhtml.empty("Bet logging is not set up",
                          "The site has no bets database role configured yet (docs/site.md)."))
    webchrome.stop()


# The whole page (summary, log, forms) is behind the passphrase (owner decision 2026-11-30):
# viewers without it see only this box.
def unlock() -> bool:
    if st.session_state.get(UNLOCK_KEY):
        return True
    secret = webui.bets_passphrase()
    if not secret:
        st.html(webhtml.empty("My bets is locked",
                              f"It needs a passphrase of at least {webui.MIN_PASSPHRASE} "
                              "characters in the app's secrets (docs/site.md)."))
        return False
    with st.form("my_bets_unlock", border=False):
        typed = st.text_input("Passphrase", type="password")
        if st.form_submit_button("Unlock"):
            if hmac.compare_digest(typed.encode(), secret.encode()):
                st.session_state[UNLOCK_KEY] = True
                st.rerun()
            time.sleep(2)  # slows down guessing
            st.error("Wrong passphrase.")
    return False


if not unlock():
    webchrome.stop()

if flash := st.session_state.pop(FLASH_KEY, None):
    st.success(flash)

try:
    raw = betstore.list_bets(eng, betstore.OWNER)
except SQLAlchemyError as exc:
    st.error("Could not read the bets table "
             f"({type(exc).__name__}; check the bets_writer role in docs/site.md).")
    webchrome.stop()
now = datetime.now(UTC)
ids = tuple(sorted({int(i) for i in raw["match_id"]}))
ctx = webui.bet_context(ids)
bets = webdata.evaluate_bets(raw, ctx, now, webui.devig_method())
bets["book"] = bets["bookmaker"].map(webdata.book_name)
bets["league_name"] = bets["league"].map(webui.league_name)


# --- logging, editing and deleting (passphrase) ----------------------------------------------

def match_label(m, with_league: bool) -> str:
    text = f"{pd.Timestamp(m.kickoff_utc):%a %d %b %H:%M} UTC · {m.home} vs {m.away}"
    return f"{webui.league_name(m.league)} · {text}" if with_league else text


def pick_match(key: str, choices: pd.DataFrame, bet=None):
    """League filter, then the match. Outside the form, so the outcome buttons can name the
    teams of the chosen match. Returns that match's row (or None)."""
    present = set(choices["league"])
    leagues = [ALL_LEAGUES, *[c for c in LEAGUES if c in present],
               *sorted(present - set(LEAGUES))]
    c1, c2 = st.columns([1, 3])
    league = c1.selectbox(
        "League", leagues, key=f"{key}_league",
        format_func=lambda c: "All leagues" if c == ALL_LEAGUES else webui.league_name(c),
        index=leagues.index(bet.league) if bet is not None and bet.league in leagues else 0)
    shown = choices if league == ALL_LEAGUES else choices[choices["league"] == league]
    rows = {int(m.id): m for m in shown.itertuples(index=False)}
    ids = list(rows)
    mid = c2.selectbox(
        "Match", ids, key=f"{key}_match",
        format_func=lambda i: match_label(rows[i], league == ALL_LEAGUES),
        index=ids.index(bet.match_id) if bet is not None and bet.match_id in rows else None,
        placeholder=f"Choose a match ({len(ids)} kick off from "
                    f"{webdata.BET_WINDOW_DAYS} days ago to {webdata.BET_WINDOW_DAYS} ahead)")
    return rows.get(mid) if mid is not None else None


def bet_form(key: str, choices: pd.DataFrame, books: tuple[str, ...], bet=None) -> dict | None:
    """The fields of one bet; returns the submitted values (or None). With ``bet``, prefilled
    for editing and with a Delete button."""
    m = pick_match(key, choices, bet)
    if m is None:
        st.caption("Choose a match to enter the pick, book, odds and stake.")
        return None
    outcomes = {"H": f"{m.home} win", "D": "Draw", "A": f"{m.away} win"}
    with st.form(key, border=False):
        c1, c2, c3, c4 = st.columns([2.6, 1.4, 1, 1], vertical_alignment="bottom")
        outcome = c1.radio("Outcome", list(outcomes), format_func=outcomes.get,
                           horizontal=True,
                           index=list(outcomes).index(bet.outcome) if bet is not None else 0)
        book = c2.selectbox("Book", books, format_func=webdata.book_name,
                            index=books.index(bet.bookmaker)
                            if bet is not None and bet.bookmaker in books else 0)
        default_odds = ""
        if bet is not None:
            default_odds = (format_american(decimal_to_american(bet.price)) if fmt == "American"
                            else f"{bet.price:.2f}")
        # the format follows the page's odds toggle (top right)
        odds_text = c3.text_input(f"Odds ({fmt})", value=default_odds,
                                  placeholder="+150" if fmt == "American" else "2.50",
                                  help="The price you got, in the format picked at the top "
                                       "right of the page.")
        stake = c4.number_input("Stake ($)", min_value=0.0, step=5.0, format="%.2f",
                                value=float(bet.stake) if bet is not None else None)
        placed = (pd.Timestamp(bet.placed_at).tz_convert(tz).to_pydatetime() if bet is not None
                  else datetime.now(tz).replace(second=0, microsecond=0))
        c5, c6, c7 = st.columns([1.3, 1.3, 2.4], vertical_alignment="bottom")
        day = c5.date_input("Placed on", value=placed.date())
        clock = c6.time_input(f"Time ({tz_name})", value=placed.time(), step=60)
        if bet is None:
            go = c7.form_submit_button("Log bet", type="primary")
            remove = False
        else:
            confirm = st.checkbox("Yes, delete this bet")
            b1, b2 = st.columns(2)
            go = b1.form_submit_button("Save changes", type="primary")
            remove = b2.form_submit_button("Delete bet")
            if remove and not confirm:
                st.error("Tick “Yes, delete this bet” first.")
                return None
            if remove:
                return {"delete": True}
        if not go:
            return None
        try:
            price = parse_odds(odds_text, fmt)
            placed_at = datetime.combine(day, clock, tzinfo=tz).astimezone(UTC)
        except ValueError as exc:
            st.error(str(exc))
            return None
        return {"match_id": int(m.id), "outcome": outcome, "bookmaker": book, "price": price,
                "stake": stake or 0.0, "placed_at": placed_at}


def save(action, *args, done: str, **fields) -> None:
    try:
        ok = action(eng, betstore.OWNER, *args, now=datetime.now(UTC), books=books, **fields)
    except ValueError as exc:
        st.error(str(exc))
        return
    except SQLAlchemyError as exc:
        st.error(f"Could not save ({type(exc).__name__}).")
        return
    if ok is False:
        st.error("That bet no longer exists.")
        return
    st.session_state[FLASH_KEY] = done
    st.rerun()


_, books = webdata.load_books()
choices = webui.bet_choices(ids)
with st.container(border=True, key="of_log_bet"):
    st.html('<div class="of-section" style="margin-top:0">Log a bet</div>')
    if choices.empty:
        st.caption(f"No matches kick off within {webdata.BET_WINDOW_DAYS} days of today.")
    else:
        new = bet_form("my_bets_add", choices, books)
        if new:
            save(betstore.add_bet, done="Bet logged.", **new)


# --- summary ---------------------------------------------------------------------------------

def money(x: float | None, signed: bool = False) -> str:
    if x is None or pd.isna(x):
        return "–"
    if signed and round(x, 2) != 0:
        return f"{'+' if x > 0 else '-'}${abs(x):,.2f}"
    if signed:
        return "$0.00"
    return f"${x:,.2f}"


def negative(x: float | None) -> bool:
    return x is not None and pd.notna(x) and round(x * 100, 1) < 0


s: Summary = summarize(bets)
n_settled = s.wins + s.losses
small = 0 < n_settled < webdata.SMALL_SAMPLE
st.html(webhtml.tiles([
    webhtml.Tile("Bets", str(s.bets), sub=f"{s.pending} pending · {s.voids} void"),
    webhtml.Tile("W–L", f"{s.wins}–{s.losses}", "Settled wins and losses; voids not counted"),
    webhtml.Tile("Staked", money(s.staked), "Every bet, pending ones included",
                 sub=f"{money(s.settled_staked)} settled"),
    webhtml.Tile("Profit", money(s.profit, signed=True), "Settled bets only",
                 negative=s.profit < 0),
    webhtml.Tile("ROI", webui.pct(s.roi),
                 "Profit / amount staked on settled bets (voids excluded)."
                 + (f" Small sample: over fewer than {webdata.SMALL_SAMPLE} settled bets ROI is "
                    "mostly luck; CLV is the steadier signal." if small else ""),
                 negative=negative(s.roi),
                 sub="small sample" if small else f"{n_settled} settled"),
    webhtml.Tile("Avg CLV", webui.pct(s.clv_mean),
                 "Price you got × closing fair probability − 1, the same measure as our track "
                 "record. A bet placed after our last pre-kickoff pull has no closing line.",
                 negative=negative(s.clv_mean), sub=f"{s.clv_n} of {s.bets} with a close"),
], compact=True))

LOSS = f"color: {webui.LOSS}"


def neg_style(v) -> str:
    return LOSS if str(v).startswith("-") else ""


def placed_text(ts) -> str:
    return f"{pd.Timestamp(ts).tz_convert(tz):%d %b %H:%M}"


def log_table(df: pd.DataFrame) -> None:
    """The bets in ``df``, one row each, newest first (the full log, or one league's bets)."""
    table = pd.DataFrame({
        f"Placed ({tz_name})": df["placed_at"].map(placed_text),
        "Match": df["match"],
        "Pick": df["pick"],
        "Book": df["book"],
        "Price": [webui.odds(p, fmt) for p in df["price"]],
        "Stake": df["stake"].map(money),
        "Fair then": [webui.odds(1 / p, fmt) if pd.notna(p) and p > 0 else "–"
                      for p in df["fair_p"]],
        "Edge": df["edge"].map(webui.pct),
        "Closing fair": [webui.odds(1 / p, fmt) if pd.notna(p) and p > 0 else "–"
                         for p in df["close_p"]],
        "CLV": df["clv"].map(webui.pct),
        "Result": df["result"].fillna("pending"),
        "Profit": df["profit"].map(lambda x: money(x, signed=True)),
    })
    st.dataframe(table.style.map(neg_style, subset=["Edge", "CLV", "Profit"])
                 .map(lambda v: LOSS if v == "loss" else "", subset=["Result"]),
                 hide_index=True, width="stretch", column_config=LOG_HELP)


LOG_HELP = {
    "Fair then": st.column_config.Column(
        help="Our fair odds from the last prediction before you placed the bet (none for a "
             "bet placed after kickoff)"),
    "Edge": st.column_config.Column(help="Fair probability then × price you got − 1"),
    "Closing fair": st.column_config.Column(
        help="The devigged sharp price at our last pull before kickoff, taken after your bet"),
    "CLV": st.column_config.Column(help="Price you got × closing fair probability − 1"),
    "Result": st.column_config.Column(help="void: postponed or cancelled match, stake returned"),
}


BREAKDOWN_HELP = {
    "Bets": "Every bet in this row, pending and void included",
    "Won": "Settled bets that won",
    "Lost": "Settled bets that lost",
    "Void": "Postponed or cancelled match: stake returned, left out of ROI",
    "Pending": "Match not finished yet",
    "Staked": "Total stake, pending bets included",
    "Profit": "Won and lost bets only",
    "ROI": "Profit / stake on won and lost bets",
    "Avg CLV": "Average closing line value: price you got × closing fair probability − 1",
    "Bets with CLV": "How many bets the Avg CLV is based on (bets with a closing line)",
}


def breakdown_table(by: str, name: str, title: str, what: str) -> None:
    """A small label (``what`` as its tooltip) and the table; clicking a row lists that row's
    bets under it."""
    t = breakdown(bets, by)
    table = pd.DataFrame({
        name: t["key"],
        "Bets": t["bets"],
        "Won": t["wins"],
        "Lost": t["losses"],
        "Void": t["voids"],
        "Pending": t["pending"],
        "Staked": t["staked"].map(money),
        "Profit": t["profit"].map(lambda x: money(x, signed=True)),
        "ROI": t["roi"].map(webui.pct),
        "Avg CLV": t["clv_mean"].map(webui.pct),
        "Bets with CLV": t["clv_n"],
    })
    config = {c: st.column_config.Column(c, help=h, alignment="right")
              for c, h in BREAKDOWN_HELP.items()}
    config[name] = st.column_config.Column(name, help=what, pinned=True)
    st.html(webhtml.label(title, what))
    styled = table.style.map(neg_style, subset=["Profit", "ROI", "Avg CLV"])
    event = st.dataframe(styled, column_config=config, hide_index=True, width="stretch",
                         key=f"my_bets_by_{by}", on_select="rerun",
                         selection_mode="single-row")
    rows = event.selection.rows
    if rows and rows[0] < len(t):
        key = t["key"].iloc[rows[0]]
        chosen = bets[bets[by] == key]
        st.html(webhtml.label(f"{key}: {len(chosen)} bet{'s' * (len(chosen) != 1)}"))
        log_table(chosen)


# --- charts ----------------------------------------------------------------------------------

CHART_SCOPE_KEY = "my_bets_chart_scope"


def card(title: str, what: str):
    """A bordered card with a heading and one line on what it shows; use as a context."""
    box = st.container(border=True)
    box.html(f'<div class="of-section" style="margin-top:0">{webhtml.esc(title)}</div>')
    box.caption(what)
    return box


def locked(n: int, what: str) -> None:
    """In place of a chart with too few bets behind it: how far along it is, plainly."""
    more = MIN_CHART_BETS - n
    st.progress(min(n / MIN_CHART_BETS, 1.0),
                text=f"{n} of {MIN_CHART_BETS} {what} so far: this chart appears after "
                     f"{more} more.")


def how_to_read(text: str) -> None:
    st.caption(f"**How to read it:** {text}")


def chart_scope() -> tuple[pd.DataFrame, str]:
    """The league picker above the charts: all leagues together, or one league. Returns the
    bets to chart and a label for them."""
    present = set(bets["league"]) if not bets.empty else set()
    options = [ALL_LEAGUES, *[c for c in LEAGUES if c in present],
               *sorted(present - set(LEAGUES))]
    if st.session_state.get(CHART_SCOPE_KEY) not in options:  # e.g. that league's bets deleted
        st.session_state[CHART_SCOPE_KEY] = ALL_LEAGUES
    choice = st.segmented_control(
        "Show charts for", options, key=CHART_SCOPE_KEY, required=True,
        format_func=lambda c: "All leagues" if c == ALL_LEAGUES else webui.league_name(c),
        help="All leagues together, or only the bets on one league's matches. Only the charts "
             "change; the tiles and the other tabs always cover every bet.")
    if choice in (None, ALL_LEAGUES):
        return bets, "all leagues"
    name = webui.league_name(choice)
    return bets[bets["league"] == choice], name


def charts() -> None:
    cb, scope = chart_scope()
    cs = summarize(cb)
    settled = cs.wins + cs.losses
    curve = profit_curve(cb)
    roll = rolling_clv(cb)
    st.caption(f"Charting {cs.bets} bet{'s' * (cs.bets != 1)} ({scope}): {settled} settled, "
               f"{cs.clv_n} with a closing line. Hover any dot, line or bar for details; a "
               f"chart appears once it has {MIN_CHART_BETS} bets behind it.")
    left, right = st.columns(2, gap="medium")
    with left, card("Profit over time", "Running profit of settled bets by date placed (lime), "
                    "against what our edge expected (dashed grey: edge × stake when placed)."):
        if settled < MIN_CHART_BETS:
            locked(settled, "settled bets")
        else:
            webui.chart(betcharts.profit_chart(curve, cb))
            how_to_read("lime above the dashed line means you have won more than the edge "
                        "predicted (good luck so far), below it less. Over many bets the two "
                        "should meet if the edge is real.")
            if missing := int((~curve["has_edge"]).sum()):
                st.caption(f"{missing} bet{'s' * (missing != 1)} without our fair price "
                           "(placed after kickoff) count as 0 expected.")
    with right, card("CLV per bet", f"One dot per bet with a closing line (red when "
                     f"negative); the line is the average of the last {ROLLING_CLV}."):
        if len(roll) < MIN_CHART_BETS:
            locked(len(roll), "bets with a closing line")
        else:
            webui.chart(betcharts.clv_chart(roll, cb))
            how_to_read("a dot above 0 means you got a better price than the market closed "
                        "at. A line that stays above 0 is the surest early sign of a real "
                        "edge, long before profit shows it.")
    left, right = st.columns(2, gap="medium")
    with left, card("ROI and CLV by book", "ROI and average CLV per sportsbook; the label "
                    "counts all its bets."):
        if settled < MIN_CHART_BETS:
            locked(settled, "settled bets")
        else:
            t = breakdown(cb, "book")
            for field, title in (("roi", "ROI"), ("clv_mean", "average CLV")):
                c = betcharts.book_bars(t, field, title)
                if c is None:
                    st.caption(f"No book has {title} yet.")
                else:
                    webui.chart(c)
            how_to_read("ROI swings with luck over few bets; average CLV is steadier, so "
                        "trust it more when the two disagree. Hover a bar for wins, losses "
                        "and how many bets have a closing line.")
    with right, card("By odds range", "American price when placed: favorites are shorter "
                     "than +100."):
        if settled < MIN_CHART_BETS:
            locked(settled, "settled bets")
        else:
            t = band_breakdown(cb)
            table = pd.DataFrame({
                "Odds range": t["key"],
                "Bets": t["bets"],
                "W–L": [f"{w}–{lo}" for w, lo in zip(t["wins"], t["losses"], strict=True)],
                "ROI": t["roi"].map(webui.pct),
                "Avg CLV": t["clv_mean"].map(webui.pct),
            })
            st.dataframe(table.style.map(neg_style, subset=["ROI", "Avg CLV"]),
                         hide_index=True, width="stretch",
                         column_config={"Odds range": st.column_config.Column(width="medium")})
            how_to_read("longshots (+250 or longer) win rarely, so their ROI swings the "
                        "most; judge them by average CLV.")


# --- below the tiles: three tabs -------------------------------------------------------------

def bet_label(b) -> str:
    return (f"#{b.id} · {placed_text(b.placed_at)} · {b.match} · {b.pick} · "
            f"{webui.odds(b.price, fmt)} · {money(b.stake)} · {b.book}")


def bets_tab() -> None:
    if bets.empty:
        st.html(webhtml.empty("No bets logged yet", "Log one in the card above."))
        return
    log_table(bets)
    by_id = {int(b.id): b for b in bets.itertuples(index=False)}
    pick = st.selectbox("Edit or delete a bet", list(by_id), index=None,
                        format_func=lambda i: bet_label(by_id[i]),
                        placeholder="Choose a bet to edit or delete")
    if pick is None:
        return
    with st.container(border=True):
        out = bet_form(f"my_bets_edit_{pick}", choices, books, bet=by_id[pick])
    if out and out.get("delete"):
        try:
            gone = betstore.delete_bet(eng, betstore.OWNER, pick)
        except SQLAlchemyError as exc:
            st.error(f"Could not delete ({type(exc).__name__}).")
        else:
            st.session_state[FLASH_KEY] = ("Bet deleted." if gone
                                           else "That bet was already deleted.")
            st.rerun()
    elif out:
        save(betstore.update_bet, pick, done="Bet updated.", **out)


def breakdowns_tab() -> None:
    if bets.empty:
        st.html(webhtml.empty("Nothing to break down yet", "Log a bet first."))
        return
    st.caption("Click a row to see its bets. Hover a column name for its definition. "
               "Won + Lost + Void + Pending = Bets.")
    breakdown_table("book", "Book", "By book", "One row per sportsbook you placed bets with")
    breakdown_table("league_name", "League", "By league",
                    "One row per league of the matches you bet on")


# Fixed labels, so the open tab stays open when the page reruns (logging, picking a league)
tab_bets, tab_charts, tab_split = st.tabs(["Bets", "Charts", "By book & league"],
                                          key="my_bets_tabs")
with tab_bets:
    bets_tab()
with tab_charts:
    charts()
with tab_split:
    breakdowns_tab()
