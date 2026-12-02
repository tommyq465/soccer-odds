"""Track record: live picks since the pricing rules were frozen (2026-11-16)."""

import altair as alt
import pandas as pd
import streamlit as st

import webdata
import webhtml
import webui

webui.header("Track record", "Live picks since the pricing rules were frozen on "
             f"{webdata.FREEZE:%d %b %Y}: real, out-of-sample results, each match and outcome "
             "counted once. The historical backtest is kept separate.")
tr = webui.track_record()

clv_help = (f"{tr.clv_n} of {tr.made} picks have a closing line. A pick made at the last pull "
            "before kickoff has no later price to compare with, so it has no CLV.")
if tr.beat_close is not None:
    clv_help += (f" Our price beat the book's own closing price on {tr.beat_close:.0%} of "
                 f"{tr.beat_close_n} settled picks.")
st.html(webhtml.tiles([
    webhtml.Tile("Picks made", str(tr.made), f"{tr.pending} pending, {tr.voids} void",
                 sub=f"{tr.pending} pending · {tr.voids} void"),
    webhtml.Tile("Settled (W–L)", f"{tr.wins}–{tr.settled - tr.wins}", "wins–losses"),
    webhtml.Tile("ROI, flat stakes", webui.pct(tr.flat_roi), f"over {tr.settled} settled picks"),
    webhtml.Tile("ROI, quarter-Kelly", webui.pct(tr.kelly_roi),
                 f"stake-weighted, over {tr.settled} settled picks"),
    webhtml.Tile("Average CLV", webui.pct(tr.clv_mean), clv_help,
                 negative=tr.clv_mean is not None and pd.notna(tr.clv_mean)
                 and round(tr.clv_mean * 100, 1) < 0,
                 sub=f"{tr.clv_n} of {tr.made} with a closing line"),
]))
if tr.settled < webdata.SMALL_SAMPLE:
    st.caption(f"Small sample: {tr.settled} settled pick(s). Below {webdata.SMALL_SAMPLE}, ROI "
               "is mostly luck; CLV is the steadier signal.")


def calibration_chart(cal: pd.DataFrame) -> None:
    # Black/grey/white theme: a light-grey dashed diagonal under white dots
    diag = alt.Chart(pd.DataFrame({"x": [0, 1], "y": [0, 1]})).mark_line(
        strokeDash=[4, 4], strokeWidth=1, color="#6B7684").encode(x="x:Q", y="y:Q")
    pts = alt.Chart(cal).mark_circle(opacity=0.9, color="#F5F7FA").encode(
        x=alt.X("predicted:Q", title="our fair probability", scale=alt.Scale(domain=[0, 1]),
                axis=alt.Axis(format="%")),
        y=alt.Y("observed:Q", title="how often it happened", scale=alt.Scale(domain=[0, 1]),
                axis=alt.Axis(format="%")),
        size=alt.Size("n:Q", title="count", scale=alt.Scale(range=[12, 220]),
                      legend=alt.Legend(columns=6)),
        tooltip=[alt.Tooltip("bin:N", title="bin"),
                 alt.Tooltip("predicted:Q", format=".1%"),
                 alt.Tooltip("observed:Q", format=".1%"), alt.Tooltip("n:Q", title="count")])
    webui.chart((diag + pts).properties(height=300))


webui.section("Calibration")
st.caption("Things we price at 40% should happen about 40% of the time: dots on the dashed "
           "line. Bigger dots hold more cases.")
left, right = st.columns(2, gap="large")
with left, st.container(key="of_cal_picks"):
    st.html(webhtml.label(f"Value bets · {tr.settled} settled"))
    if tr.pick_calibration.empty:
        st.html(webhtml.empty("No settled value bets yet", "Dots appear once picks settle."))
    else:
        calibration_chart(tr.pick_calibration)
with right, st.container(key="of_cal_fair"):
    st.html(webhtml.label(f"All fair odds · {tr.fair_matches} finished matches, 3 outcomes each"))
    if tr.fair_calibration.empty:
        st.html(webhtml.empty("No finished matches yet",
                              "None with a prediction since the freeze."))
    else:
        calibration_chart(tr.fair_calibration)

webui.section("Settled picks")
fmt = webui.fmt()
s = tr.picks[tr.picks["result"].isin(("win", "loss", "void"))] if not tr.picks.empty \
    else tr.picks
if s.empty:
    st.html(webhtml.empty("None yet", "Settled picks appear here after their matches finish."))
else:
    s = s.sort_values("kickoff_utc", ascending=False)
    table = pd.DataFrame({
        "Kickoff": s["kickoff_utc"].map(webui.kickoff),
        "Match": s["match"],
        "Score": [f"{h:.0f}–{a:.0f}" if pd.notna(h) else "–"
                  for h, a in zip(s["home_goals"], s["away_goals"], strict=True)],
        "Pick": s["pick"],
        "Book": s["bookmaker"].map(webdata.book_name),
        "Price": [webui.odds_value(p, fmt) for p in s["price"]],
        "Closing price": [webui.odds_value(p, fmt) for p in s["closing_price"]],
        "Edge": s["ev"].map(webui.pct_value),
        "CLV": s["clv"].map(webui.pct_value),
        "Result": s["result"],
    })
    webui.table(table, {"Price": webui.ODDS, "Closing price": webui.ODDS, "Edge": webui.PCT,
                        "CLV": webui.PCT, "Result": webui.RESULT}, fmt, pinned="Kickoff",
                help={"Closing price": "The same book's price at our last pull before kickoff",
                      "Edge": "Our fair probability × the price − 1, when the pick was made",
                      "CLV": "Price × closing fair probability − 1"})
