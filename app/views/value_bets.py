"""Value bets: a live-status strip, then the current, unheld value bets as cards."""

import streamlit as st

import webdata
import webhtml
import webui

min_ev = webui.min_ev()
webui.header("Value bets", f"Prices at legal Indiana sportsbooks that pay at least {min_ev:.0%} "
             "more than our fair odds; most days there are none.")
fmt = webui.fmt()

board = webui.board()
bets = webdata.current_value_bets(board)
n_held = int(board.picks["held"].sum()) if not board.picks.empty else 0
n_priced = sum(int(m) in board.latest.index for m in board.matches["id"]) \
    if not board.matches.empty else 0
t = webdata.last_update(board)

st.html(webhtml.tiles([
    webhtml.Tile("Value bets now", str(len(bets)),
                 sub=f"{n_held} more on news hold" if n_held else None),
    webhtml.Tile("Matches priced", str(n_priced),
                 help=f"Matches in the next {webdata.HORIZON_DAYS} days with a fair price",
                 sub=f"of {len(board.matches)} in the next {webdata.HORIZON_DAYS} days"),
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
