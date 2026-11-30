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

import betstore
import webdata
import webhtml
import webui
from oddsmaker.pricing.my_bets import Summary, breakdown, parse_odds, summarize
from oddsmaker.pricing.odds import decimal_to_american, format_american

UNLOCK_KEY = "my_bets_unlocked"
FLASH_KEY = "my_bets_flash"
OUTCOME_LABEL = {"H": "Home", "D": "Draw", "A": "Away"}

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


def stop() -> None:
    """End the page early. st.stop() also skips streamlit_app's footer, so draw it here."""
    webui.footer()
    st.stop()


eng = webui.bets_engine()
if eng is None:
    st.html(webhtml.empty("Bet logging is not set up",
                          "The site has no bets database role configured yet (docs/site.md)."))
    stop()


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
    stop()

if flash := st.session_state.pop(FLASH_KEY, None):
    st.success(flash)

try:
    raw = betstore.list_bets(eng, betstore.OWNER)
except SQLAlchemyError as exc:
    st.error("Could not read the bets table "
             f"({type(exc).__name__}; check the bets_writer role in docs/site.md).")
    stop()
now = datetime.now(UTC)
ids = tuple(sorted({int(i) for i in raw["match_id"]}))
ctx = webui.bet_context(ids)
bets = webdata.evaluate_bets(raw, ctx, now, webui.devig_method())
bets["book"] = bets["bookmaker"].map(webdata.book_name)
bets["league_name"] = bets["league"].map(webui.league_name)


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
st.html(webhtml.tiles([
    webhtml.Tile("Bets", str(s.bets), sub=f"{s.pending} pending · {s.voids} void"),
    webhtml.Tile("W–L", f"{s.wins}–{s.losses}", "Settled wins and losses; voids not counted"),
    webhtml.Tile("Total staked", money(s.staked), "Every bet, pending ones included",
                 sub=f"{money(s.settled_staked)} on settled bets"),
    webhtml.Tile("Profit", money(s.profit, signed=True), "Settled bets only",
                 negative=s.profit < 0),
    webhtml.Tile("ROI", webui.pct(s.roi), "Profit / amount staked on settled bets (voids "
                 "excluded)", negative=negative(s.roi),
                 sub=f"over {s.wins + s.losses} settled"),
    webhtml.Tile("Average CLV", webui.pct(s.clv_mean),
                 "Price you got × closing fair probability − 1, the same measure as our track "
                 "record. A bet placed after our last pre-kickoff pull has no closing line.",
                 negative=negative(s.clv_mean), sub=f"{s.clv_n} of {s.bets} with a closing line"),
]))
if 0 < s.wins + s.losses < webdata.SMALL_SAMPLE:
    st.caption(f"Small sample: {s.wins + s.losses} settled bet(s). ROI over this few bets is "
               "mostly luck; CLV is the steadier signal.")

LOSS = f"color: {webui.LOSS}"


def neg_style(v) -> str:
    return LOSS if str(v).startswith("-") else ""


def breakdown_table(by: str, title: str) -> None:
    t = breakdown(bets, by)
    table = pd.DataFrame({
        title: t["key"],
        "Bets": t["bets"],
        "W–L–V": [f"{w}–{lo}–{v}" for w, lo, v in zip(t["wins"], t["losses"], t["voids"],
                                                     strict=True)],
        "Pending": t["pending"],
        "Staked": t["staked"].map(money),
        "Profit": t["profit"].map(lambda x: money(x, signed=True)),
        "ROI": t["roi"].map(webui.pct),
        "Avg CLV": t["clv_mean"].map(webui.pct),
        "CLV n": t["clv_n"],
    })
    st.dataframe(table.style.map(neg_style, subset=["Profit", "ROI", "Avg CLV"]),
                 hide_index=True, width="stretch")


if not bets.empty:
    webui.section("Breakdowns", "Sample sizes in every row: Bets, W–L–V and CLV n.")
    # stacked, full width: nine columns do not fit side by side
    st.html(webhtml.label("By book"))
    breakdown_table("book", "Book")
    st.html(webhtml.label("By league"))
    breakdown_table("league_name", "League")


# --- the log ---------------------------------------------------------------------------------

def placed_text(ts) -> str:
    return f"{pd.Timestamp(ts).tz_convert(tz):%d %b %H:%M}"


def bet_label(b) -> str:
    return (f"#{b.id} · {b.match} · {b.pick} · {webui.odds(b.price, fmt)} · "
            f"{money(b.stake)} · {b.book}")


webui.section("Bets")
if bets.empty:
    st.html(webhtml.empty("No bets logged yet", "Bets you log below appear here."))
else:
    result = bets["result"].fillna("pending")
    table = pd.DataFrame({
        f"Placed ({tz_name})": bets["placed_at"].map(placed_text),
        "Match": bets["match"],
        "Pick": bets["pick"],
        "Book": bets["book"],
        "Price": [webui.odds(p, fmt) for p in bets["price"]],
        "Stake": bets["stake"].map(money),
        "Fair then": [webui.odds(1 / p, fmt) if pd.notna(p) and p > 0 else "–"
                      for p in bets["fair_p"]],
        "Edge": bets["edge"].map(webui.pct),
        "Closing fair": [webui.odds(1 / p, fmt) if pd.notna(p) and p > 0 else "–"
                         for p in bets["close_p"]],
        "CLV": bets["clv"].map(webui.pct),
        "Result": result,
        "Profit": bets["profit"].map(lambda x: money(x, signed=True)),
    })
    st.dataframe(table.style.map(neg_style, subset=["Edge", "CLV", "Profit"])
                 .map(lambda v: LOSS if v == "loss" else "", subset=["Result"]),
                 hide_index=True, width="stretch")
    st.caption("Fair then: our fair odds from the last prediction before you placed the bet "
               "(none for a bet placed after kickoff). Closing fair: the devigged sharp price "
               "at our last pull before kickoff, taken after your bet. Void: postponed or "
               "cancelled match.")


# --- logging, editing and deleting (passphrase) ----------------------------------------------

def bet_form(key: str, choices: pd.DataFrame, books: tuple[str, ...], bet=None) -> dict | None:
    """The fields of one bet; returns the submitted values (or None). With ``bet``, prefilled
    for editing and with a Delete button."""
    labels = dict(zip(choices["id"], choices["label"], strict=True))
    match_ids = list(labels)
    with st.form(key):
        mid = st.selectbox("Match", match_ids, format_func=labels.get,
                           index=match_ids.index(bet.match_id) if bet is not None else None,
                           placeholder="Choose a match (kickoff from 14 days ago to 14 ahead)")
        c1, c2, c3 = st.columns(3)
        outcome = c1.radio("Outcome", list(OUTCOME_LABEL), format_func=OUTCOME_LABEL.get,
                           horizontal=True,
                           index=list(OUTCOME_LABEL).index(bet.outcome) if bet is not None
                           else 0)
        book = c2.selectbox("Book", books, format_func=webdata.book_name,
                            index=books.index(bet.bookmaker)
                            if bet is not None and bet.bookmaker in books else 0)
        odds_fmt = c3.radio("Odds as", webui.FORMATS, horizontal=True,
                            index=webui.FORMATS.index(fmt))
        c4, c5, c6, c7 = st.columns(4)
        default_odds = ""
        if bet is not None:
            default_odds = (format_american(decimal_to_american(bet.price)) if fmt == "American"
                            else f"{bet.price:.2f}")
        odds_text = c4.text_input("Odds you got", value=default_odds,
                                  placeholder="+150 or 2.50")
        stake = c5.number_input("Stake ($)", min_value=0.0, step=5.0, format="%.2f",
                                value=float(bet.stake) if bet is not None else None)
        placed = (pd.Timestamp(bet.placed_at).tz_convert(tz).to_pydatetime() if bet is not None
                  else datetime.now(tz).replace(second=0, microsecond=0))
        day = c6.date_input("Placed on", value=placed.date())
        clock = c7.time_input(f"Time ({tz_name})", value=placed.time(), step=60)
        if bet is None:
            go = st.form_submit_button("Log bet", type="primary")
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
            if mid is None:
                raise ValueError("Choose a match.")
            price = parse_odds(odds_text, odds_fmt)
            placed_at = datetime.combine(day, clock, tzinfo=tz).astimezone(UTC)
        except ValueError as exc:
            st.error(str(exc))
            return None
        return {"match_id": int(mid), "outcome": outcome, "bookmaker": book, "price": price,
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


webui.section("Log a bet")
_, books = webdata.load_books()
choices = webui.bet_choices(ids)
if choices.empty:
    st.html(webhtml.notice("No matches kick off within 14 days of today."))
else:
    new = bet_form("my_bets_add", choices, books)
    if new:
        save(betstore.add_bet, done="Bet logged.", **new)

if not bets.empty:
    webui.section("Edit or delete a bet")
    by_id = {int(b.id): b for b in bets.itertuples(index=False)}
    pick = st.selectbox("Bet", list(by_id), format_func=lambda i: bet_label(by_id[i]),
                        index=None, placeholder="Choose a bet")
    if pick is not None:
        b = by_id[pick]
        out = bet_form(f"my_bets_edit_{pick}", choices, books, bet=b)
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
