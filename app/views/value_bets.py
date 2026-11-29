"""Value bets: the current, unheld value bets."""

import pandas as pd
import streamlit as st

import webdata
import webui

st.title("Value bets")
min_ev = webui.min_ev()
st.markdown(f"Prices at legal Indiana sportsbooks that pay at least {min_ev:.0%} more than our "
            "fair odds; most days there are none.")
fmt = webui.fmt()

board = webui.board()
bets = webdata.current_value_bets(board)
n_held = int(board.picks["held"].sum()) if not board.picks.empty else 0

if bets.empty:
    st.info(f"**No value bets right now** across {len(board.matches)} upcoming matches. That is "
            "normal: the Indiana books rarely beat the sharp market by that much.",
            icon=":material/check_circle:")
else:
    table = pd.DataFrame({
        "Kickoff": bets["kickoff_utc"].map(webui.kickoff),
        "League": bets["league"].map(webui.league_name),
        "Match": bets["match"],
        "Pick": bets["pick"],
        "Fair odds": [webui.odds(1 / p, fmt) for p in bets["p_fair"]],
        "Best price": [webui.odds(p, fmt) for p in bets["price"]],
        "Book": bets["book"],
        "Edge": bets["ev"].map(webui.pct),
        "Stake": bets["stake_frac"].map(lambda x: f"{x * 100:.1f}%"),
        "As of": [f"{webui.sharp_label(s)}, {webui.age(t, board.now)}"
                  for s, t in zip(bets["sharp_source"], bets["sharp_taken_at"], strict=True)],
    })
    col = st.column_config.Column
    st.dataframe(table, hide_index=True, width="stretch", column_config={
        "Fair odds": col(help="Our fair odds: the sharp price with the bookmaker margin removed."),
        "Best price": col(help="The best price at a legal Indiana sportsbook."),
        "Edge": col(help="Our fair probability × the book's decimal price − 1."),
        "Stake": col(help="Suggested stake as a share of bankroll: a quarter of the Kelly "
                          "stake, capped at 2%."),
        "As of": col(help="Age of the sharp price that judged the bet; a bet needs one taken "
                          "within 2 hours of the book's price."),
    })
    with_expl = bets.dropna(subset=["explanation"])
    if not with_expl.empty:
        st.subheader("Why these bets", help="Written by the review agent; every number in it "
                     "was checked against our database.")
        for r in with_expl.itertuples():
            st.markdown(f"**{webui.md(r.match)}, {webui.md(r.pick)}:** "
                        f"{webui.md(r.explanation)}")

if n_held:
    st.warning(f"{n_held} more value bet(s) on news hold until a newer sharp price confirms "
               "them; see Matches.", icon=":material/pause_circle:")
