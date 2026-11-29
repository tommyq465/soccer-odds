"""Track record: live picks since the pricing rules were frozen (2026-11-16)."""

import altair as alt
import pandas as pd
import streamlit as st

import webdata
import webui

st.title("Track record")
tr = webui.track_record()
st.markdown(f"Live picks since the pricing rules were frozen on {webdata.FREEZE:%d %b %Y}; the "
            "historical backtest is kept separate.", help=(
                "These are real, out-of-sample results. Each match and outcome counts once, at "
                "the first time we flagged it."))


def metric(label: str, value, help_text: str) -> str:
    return (f'<div class="of-metric"><div class="k" title="{webui.esc(help_text)}">'
            f'{webui.esc(label)}</div><div class="v">{webui.esc(value)}</div></div>')


clv_help = (f"{tr.clv_n} of {tr.made} picks have a closing line. A pick made at the last pull "
            "before kickoff has no later price to compare with, so it has no CLV.")
if tr.beat_close is not None:
    clv_help += (f" Our price beat the book's own closing price on {tr.beat_close:.0%} of "
                 f"{tr.beat_close_n} settled picks.")
st.markdown('<div class="of-metrics">' + "".join([
    metric("Picks made", tr.made, f"{tr.pending} pending, {tr.voids} void"),
    metric("Settled (W–L)", f"{tr.wins}–{tr.settled - tr.wins}", "wins–losses"),
    metric("ROI, flat stakes", webui.pct(tr.flat_roi), f"over {tr.settled} settled picks"),
    metric("ROI, quarter-Kelly", webui.pct(tr.kelly_roi),
           f"stake-weighted, over {tr.settled} settled picks"),
    metric("Average CLV", webui.pct(tr.clv_mean), clv_help),
]) + "</div>", unsafe_allow_html=True)
if tr.settled < webdata.SMALL_SAMPLE:
    st.markdown('<div class="of-updated" style="margin-bottom:1rem">'
                f"Small sample: {tr.settled} settled pick(s). Below {webdata.SMALL_SAMPLE}, "
                "ROI is mostly luck; CLV is the steadier signal.</div>",
                unsafe_allow_html=True)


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


st.subheader("Calibration", help=(
    "If our probabilities are right, things we price at 40% happen about 40% of the time: the "
    "dots sit on the dashed line. Bigger dots hold more cases."))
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

st.subheader("Settled picks")
fmt = webui.fmt()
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
