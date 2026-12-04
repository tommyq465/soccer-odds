"""Value bets: a live-status strip, then the current, unheld value bets as cards."""

import pandas as pd
import streamlit as st

import webdata
import webhtml
import webui

min_ev = webui.min_ev()
webui.header("Value bets", f"Prices at legal Indiana sportsbooks that pay at least {min_ev:.0%} "
             "more than our fair odds; most days there are none.")
note = webui.rules_change_note()
if note:
    st.html(webhtml.notice(note))
fmt = webui.fmt()

board = webui.board()
bets = webdata.current_value_bets(board)
n_held = int(board.picks["held"].sum()) if not board.picks.empty else 0
n_priced = sum(int(m) in board.latest.index for m in board.matches["id"]) \
    if not board.matches.empty else 0
t = webdata.last_update(board)
avg_all, avg_best, n_costed = webdata.board_costs(board)

st.html(webhtml.tiles([
    webhtml.Tile("Value bets now", str(len(bets)),
                 sub=f"{n_held} more on news hold" if n_held else None),
    webhtml.Tile("Matches priced", str(n_priced),
                 help=f"Matches in the next {webdata.HORIZON_DAYS} days with a fair price",
                 sub=f"of {len(board.matches)} in the next {webdata.HORIZON_DAYS} days"),
    webhtml.Tile("Cost per $100", webui.cost_text(avg_all),
                 "What a $100 bet costs on average if our fair odds are right, over every "
                 f"Indiana price on the {n_costed} priced outcomes of upcoming matches: "
                 "−(fair probability × decimal price − 1) × $100. See Sportsbooks for each "
                 "book.", sub=(f"{webui.cost_text(avg_best)} at the cheapest book"
                               if avg_best is not None else None)),
    webhtml.Tile("Last updated", webui.age(t, board.now) if t is not None else "–",
                 sub=webui.updated_text().split(" (")[0] if t is not None else None),
]))

if bets.empty:
    st.html(webhtml.empty(
        "No value bets right now",
        f"Across {len(board.matches)} upcoming matches. That is normal: the Indiana books "
        "rarely beat the sharp market by that much."))
else:
    st.html("".join(webhtml.bet_card(webhtml.BetCard(
        league=webui.league_name(r.league), kickoff=webui.kickoff(r.kickoff_utc),
        match=r.match, pick=r.pick, fair=webui.odds(1 / r.p_fair, fmt),
        price=webui.odds(r.price, fmt), book=r.book, edge=webui.pct(r.ev),
        stake=f"{r.stake_frac * 100:.1f}% of bankroll",
        as_of=f"a {webui.sharp_label(r.sharp_source)} price taken "
              f"{webui.age(r.sharp_taken_at, board.now)}",
        explanation=r.explanation if isinstance(r.explanation, str) else None))
        for r in bets.itertuples()))
    st.caption("Stake: a quarter of the Kelly stake, capped at 2% of bankroll. A bet needs a "
               "sharp price taken within 2 hours of the book's price. The explanation is "
               "written by the review agent; every number in it was checked against our "
               "database.")

if n_held:
    st.html(webhtml.notice(f"{n_held} more value bet(s) on news hold until a newer sharp "
                           "price confirms them; see Matches."))


# --- every value bet ever made, collapsed until opened ---------------------------------------

RULES_MIN_EV = {r.version: r.min_ev for r in webdata.rules_periods()}


def history_table(h: pd.DataFrame) -> pd.DataFrame:
    return pd.DataFrame({
        "Made (UTC)": [f"{pd.Timestamp(t):%d %b %Y %H:%M}" for t in h["created_at"]],
        "Kickoff": h["kickoff_utc"].map(webui.kickoff),
        "League": h["league"].map(webui.league_name),
        "Match": h["match"],
        "Pick": h["pick"],
        "Book": h["bookmaker"].map(webdata.book_name),
        "Price": [webui.odds_value(p, fmt) for p in h["price"]],
        "Fair": [webui.odds_value(1 / p, fmt) if pd.notna(p) and p > 0 else None
                 for p in h["p_fair"]],
        "Edge": h["ev"].map(webui.pct_value),
        "Closing price": [webui.odds_value(p, fmt) for p in h["closing_price"]],
        "CLV": h["clv"].map(webui.pct_value),
        "Score": [f"{a:.0f}–{b:.0f}" if pd.notna(a) and pd.notna(b) else "–"
                  for a, b in zip(h["home_goals"], h["away_goals"], strict=True)],
        "Result": h["result"].fillna("pending"),
        "Rules": [f"{v} · {RULES_MIN_EV[v]:.0%}" if v in RULES_MIN_EV else v
                  for v in h["rules_version"]],
    })


history = webui.pick_history()
with st.expander(f"All past value bets ({len(history)})"):
    if history.empty:
        st.caption("No value bets have been made yet.")
    else:
        webui.table(history_table(history),
                    {"Price": webui.ODDS, "Fair": webui.ODDS, "Edge": webui.PCT,
                     "Closing price": webui.ODDS, "CLV": webui.PCT, "Result": webui.RESULT},
                    fmt, pinned="Made (UTC)",
                    help={"Rules": "The pricing rules the bet was made under: the minimum edge "
                                   "at the time"})
        st.caption("Every value bet we have published, newest first, each match and outcome "
                   "once (the first time it qualified, at that price). Edge is from when it "
                   "was made; CLV compares that price with the closing sharp line.")
        early = int((history["created_at"] < webdata.FREEZE).sum())
        if early:
            st.caption(f"{early} of these were made before the pricing rules were frozen on "
                       f"{webdata.FREEZE:%d %b %Y}; Track record leaves them out.")
