"""Track record: live picks since the pricing rules were frozen (2026-11-16)."""

import altair as alt
import pandas as pd
import streamlit as st

import webdata
import webui

st.title("Track record")
tr = webui.track_record()
st.write(f"Only picks made after the pricing rules were frozen on "
         f"{webdata.FREEZE:%d %B %Y} count here. These are real, out-of-sample results; the "
         "historical backtest is kept separate. Each match and outcome counts once, at the "
         "first time we flagged it.")

if tr.settled < webdata.SMALL_SAMPLE:
    st.warning(f"**Small sample: {tr.settled} settled pick(s).** With fewer than "
               f"{webdata.SMALL_SAMPLE} settled picks, ROI is mostly luck: a few results can "
               "swing it by tens of percent. Closing-line value (CLV) is the steadier signal.",
               icon=":material/info:")

c = st.columns(5)
c[0].metric("Picks made", tr.made, help=f"{tr.pending} pending, {tr.voids} void")
c[1].metric("Settled", f"{tr.wins}–{tr.settled - tr.wins}", help="wins–losses")
c[2].metric("ROI, flat stakes", webui.pct(tr.flat_roi), help=f"over {tr.settled} settled picks")
c[3].metric("ROI, quarter-Kelly", webui.pct(tr.kelly_roi),
            help=f"stake-weighted, over {tr.settled} settled picks")
c[4].metric("Average CLV", webui.pct(tr.clv_mean),
            help=f"{tr.clv_n} of {tr.made} picks have a closing line")
st.caption(f"Samples: ROI over {tr.settled} settled picks; CLV over {tr.clv_n} of {tr.made} "
           "picks. A pick made at the last pull before kickoff has no later price to compare "
           "with, so it has no CLV."
           + (f" Our price beat the book's own closing price on {tr.beat_close:.0%} of "
              f"{tr.beat_close_n} settled picks." if tr.beat_close is not None else ""))


def calibration_chart(cal: pd.DataFrame) -> None:
    # Black/grey/white theme: a light-grey dashed diagonal under white dots
    diag = alt.Chart(pd.DataFrame({"x": [0, 1], "y": [0, 1]})).mark_line(
        strokeDash=[6, 4], strokeWidth=1.5, color="#A3A3A3").encode(x="x:Q", y="y:Q")
    pts = alt.Chart(cal).mark_circle(opacity=0.85, color="#FFFFFF", stroke="#0E0E0E",
                                     strokeWidth=1).encode(
        x=alt.X("predicted:Q", title="our fair probability", scale=alt.Scale(domain=[0, 1]),
                axis=alt.Axis(format="%")),
        y=alt.Y("observed:Q", title="how often it happened", scale=alt.Scale(domain=[0, 1]),
                axis=alt.Axis(format="%")),
        size=alt.Size("n:Q", title="count"),
        tooltip=[alt.Tooltip("bin:N", title="bin"),
                 alt.Tooltip("predicted:Q", format=".1%"),
                 alt.Tooltip("observed:Q", format=".1%"), alt.Tooltip("n:Q", title="count")])
    st.altair_chart((diag + pts).properties(height=320), width="stretch")


st.subheader("Calibration")
st.write("If our probabilities are right, things we price at 40% happen about 40% of the time: "
         "the dots sit on the dashed line. Bigger dots hold more cases.")
left, right = st.columns(2)
with left:
    st.markdown(f"**Value bets** ({tr.settled} settled)")
    if tr.pick_calibration.empty:
        st.caption("No settled value bets yet.")
    else:
        calibration_chart(tr.pick_calibration)
with right:
    st.markdown(f"**All fair odds** ({tr.fair_matches} finished matches, 3 outcomes each)")
    if tr.fair_calibration.empty:
        st.caption("No finished matches with a prediction since the freeze yet.")
    else:
        calibration_chart(tr.fair_calibration)
        if tr.fair_matches < webdata.SMALL_SAMPLE:
            st.caption("Still a small sample; expect the dots to scatter.")

st.subheader("Settled picks")
fmt = webui.odds_format_toggle()
s = tr.picks[tr.picks["result"].isin(("win", "loss", "void"))] if not tr.picks.empty \
    else tr.picks
if s.empty:
    st.caption("None yet.")
else:
    s = s.sort_values("kickoff_utc", ascending=False)
    st.dataframe(pd.DataFrame({
        "Kickoff": s["kickoff_utc"].map(webui.kickoff),
        "Match": s["match"],
        "Score": [f"{h:.0f}–{a:.0f}" if pd.notna(h) else "–"
                  for h, a in zip(s["home_goals"], s["away_goals"], strict=True)],
        "Pick": s["pick"],
        "Book": s["bookmaker"].map(webdata.book_name),
        "Price": [webui.odds(p, fmt) for p in s["price"]],
        "Closing price": [webui.odds(p, fmt) for p in s["closing_price"]],
        "Edge": s["ev"].map(webui.pct),
        "CLV": s["clv"].map(webui.pct),
        "Result": s["result"],
    }), hide_index=True, width="stretch")
