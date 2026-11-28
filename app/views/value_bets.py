"""Value bets: the current, unheld value bets."""

import pandas as pd
import streamlit as st

import webdata
import webui

st.title("Value bets")
min_ev = webui.min_ev()
st.write(f"A value bet is a price at a legal Indiana sportsbook that pays at least "
         f"{min_ev:.0%} more than our fair odds say it should. Most days there are none.")
fmt = webui.odds_format_toggle()

board = webui.board()
bets = webdata.current_value_bets(board)
n_held = int(board.picks["held"].sum()) if not board.picks.empty else 0

if bets.empty:
    st.info(f"**No value bets right now.** None of the {len(board.matches)} upcoming matches "
            f"has a sportsbook price at least {min_ev:.0%} above our fair odds. That is "
            "normal: the Indiana books rarely beat the sharp market by that much.",
            icon=":material/check_circle:")
else:
    table = pd.DataFrame({
        "Kickoff": bets["kickoff_utc"].map(webui.kickoff),
        "League": bets["league"].map(webui.league_name),
        "Match": bets["match"],
        "Pick": bets["pick"],
        "Our fair odds": [webui.odds(1 / p, fmt) for p in bets["p_fair"]],
        "Best Indiana price": [webui.odds(p, fmt) for p in bets["price"]],
        "Book": bets["book"],
        "Edge": bets["ev"].map(webui.pct),
        "Suggested stake": bets["stake_frac"].map(lambda x: f"{x * 100:.1f}% of bankroll"),
        "As of": [f"{webui.sharp_label(s)}, {webui.age(t, board.now)}"
                  for s, t in zip(bets["sharp_source"], bets["sharp_taken_at"], strict=True)],
    })
    st.dataframe(table, hide_index=True, width="stretch")
    st.caption("Edge = our fair probability × the book's decimal price − 1. Suggested stake = "
               "a quarter of the Kelly stake, capped at 2% of bankroll. \"As of\" is the age "
               "of the sharp price that judged the bet; a bet needs one taken within 2 hours "
               "of the book's price.")
    with_expl = bets.dropna(subset=["explanation"])
    if not with_expl.empty:
        st.subheader("Why these bets")
        for r in with_expl.itertuples():
            st.markdown(f"**{webui.md(r.match)}, {webui.md(r.pick)}:** "
                        f"{webui.md(r.explanation)}")
        st.caption("Written by the review agent; every number in it was checked against our "
                   "database.")

if n_held:
    st.warning(f"{n_held} more value bet(s) are on news hold: key-player news arrived after "
               "the sharp price that judged them. They come back only if a newer sharp price "
               "still shows value. See the Matches page.", icon=":material/pause_circle:")

st.caption(f"Data cached for {webui.CACHE_TTL // 60} minutes; loaded "
           f"{webui.kickoff(board.now)}.")
