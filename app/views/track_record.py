"""Track record: live picks per pricing rules version. v1 (MIN_EV 3%) was frozen 2026-11-16, v2
(1%) on 2026-12-04 (user decision); each version counts only its own picks, from its own freeze
date, and earlier versions keep their own section, never re-scored at a newer threshold."""

import altair as alt
import pandas as pd
import streamlit as st

import webdata
import webhtml
import webui

periods = webdata.rules_periods()
cur, older = periods[-1], periods[:-1]
webui.header("Track record", f"Live value bets under the current pricing rules ({cur.version}, an "
             f"edge of at least {cur.min_ev:.0%}), counted from {webui.day(cur.frozen_at)} "
             "when they were frozen: real, out-of-sample results, each match and outcome "
             "counted once. Earlier rules keep their own section below; the historical backtest "
             "is kept separate.")
note = webui.rules_change_note()
if note:
    st.html(webhtml.notice(note))
tr = webui.track_record(cur.version, cur.start)


def period_label(r) -> str:
    if r.ended_at is None:
        return f"Rules {r.version} · {r.min_ev:.0%} edge · since {webui.day(r.frozen_at)}"
    end = f"{webui.day(r.frozen_at)} – {webui.day(r.ended_at)}"
    return f"Rules {r.version} · {r.min_ev:.0%} edge · {end}"


def record_tiles(t: webdata.TrackRecord) -> None:
    clv_help = (f"{t.clv_n} of {t.made} picks have a closing line. A pick made at the last pull "
                "before kickoff has no later price to compare with, so it has no CLV.")
    if t.beat_close is not None:
        clv_help += (f" Our price beat the book's own closing price on {t.beat_close:.0%} of "
                     f"{t.beat_close_n} settled picks.")
    st.html(webhtml.tiles([
        webhtml.Tile("Picks made", str(t.made), f"{t.pending} pending, {t.voids} void",
                     sub=f"{t.pending} pending · {t.voids} void"),
        webhtml.Tile("Settled (W–L)", f"{t.wins}–{t.settled - t.wins}", "wins–losses"),
        webhtml.Tile("ROI, flat stakes", webui.pct(t.flat_roi),
                     f"over {t.settled} settled picks"),
        webhtml.Tile("ROI, quarter-Kelly", webui.pct(t.kelly_roi),
                     f"stake-weighted, over {t.settled} settled picks"),
        webhtml.Tile("Average CLV", webui.pct(t.clv_mean), clv_help,
                     negative=t.clv_mean is not None and pd.notna(t.clv_mean)
                     and round(t.clv_mean * 100, 1) < 0,
                     sub=f"{t.clv_n} of {t.made} with a closing line"),
    ]))
    if t.settled < webdata.SMALL_SAMPLE:
        st.caption(f"Small sample: {t.settled} settled pick(s). Below {webdata.SMALL_SAMPLE}, "
                   "ROI is mostly luck; CLV is the steadier signal.")


st.html(webhtml.label(period_label(cur)))
record_tiles(tr)


BAND = 0.05  # the faint "well calibrated" band: within 5 points of the diagonal


def calibration_chart(cal: pd.DataFrame) -> None:
    """Our calibration curve in lime (our fair odds' color) over the dashed diagonal of
    perfect calibration and a faint band 5 points either side; each dot is a probability bin,
    sized by how many cases it holds."""
    cal = cal.sort_values("predicted").assign(
        pred_text=lambda c: c["predicted"].map(lambda v: f"{v:.0%}"),
        obs_text=lambda c: c["observed"].map(lambda v: f"{v:.0%}"))
    unit = alt.Scale(domain=[0, 1], nice=False)
    x = alt.X("x:Q", title="our fair probability", scale=unit,
              axis=alt.Axis(format="%", values=[0, 0.25, 0.5, 0.75, 1], grid=True))
    y = alt.Y("y:Q", title="how often it happened", scale=unit,
              axis=alt.Axis(format="%", values=[0, 0.25, 0.5, 0.75, 1]))
    line_df = pd.DataFrame({"x": [0.0, 1.0], "y": [0.0, 1.0]})
    xs = [0.0, BAND, 1 - BAND, 1.0]
    band_df = pd.DataFrame({"x": xs, "lo": [max(v - BAND, 0.0) for v in xs],
                            "hi": [min(v + BAND, 1.0) for v in xs]})
    band = alt.Chart(band_df).mark_area(color=webui.ACCENT, opacity=0.07).encode(
        x=x, y=alt.Y("lo:Q", scale=unit), y2="hi:Q")
    diag = alt.Chart(line_df).mark_line(strokeDash=[4, 4], strokeWidth=1,
                                        color="#6B7684").encode(x=x, y=y)
    pts = cal.rename(columns={"predicted": "x", "observed": "y"})
    base = alt.Chart(pts)
    curve = base.mark_line(color=webui.ACCENT, strokeWidth=2).encode(x=x, y=y)
    dots = base.mark_circle(color=webui.ACCENT, opacity=1, stroke="#0B0F14",
                            strokeWidth=2).encode(
        x=x, y=y, size=alt.Size("n:Q", legend=None, scale=alt.Scale(range=[40, 380])),
        tooltip=[alt.Tooltip("obs_text:N", title="Happened"),
                 alt.Tooltip("pred_text:N", title="We priced it at"),
                 alt.Tooltip("n:Q", title="Cases"), alt.Tooltip("bin:N", title="Bin")])
    webui.chart((band + diag + curve + dots).properties(height=300))


webui.section("Calibration")
st.caption("Things we price at 40% should happen about 40% of the time: the lime curve "
           "on the dashed line, inside the faint band (within 5 points). Bigger dots hold more "
           "cases; hover one for its numbers.")
left, right = st.columns(2, gap="large")
with left, st.container(key="of_cal_picks"):
    st.html(webhtml.label(f"Value bets ({cur.version}) · {tr.settled} settled"))
    if tr.pick_calibration.empty:
        st.html(webhtml.empty("No settled value bets yet", "Dots appear once picks settle."))
    else:
        calibration_chart(tr.pick_calibration)
with right, st.container(key="of_cal_fair"):
    st.html(webhtml.label(f"All fair odds · {tr.fair_matches} finished matches, 3 outcomes each",
                          "Every finished match since the first freeze "
                          f"({webui.day(webdata.FREEZE)}): fair odds do not depend on the "
                          "value-bet threshold"))
    if tr.fair_calibration.empty:
        st.html(webhtml.empty("No finished matches yet",
                              "None with a prediction since the freeze."))
    else:
        calibration_chart(tr.fair_calibration)

def settled_table(t: webdata.TrackRecord) -> None:
    s = t.picks
    if not s.empty:
        s = s[s["result"].isin(("win", "loss", "void"))]
    if s.empty:
        st.html(webhtml.empty("None yet",
                              "Settled picks appear here after their matches finish."))
        return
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


fmt = webui.fmt()
webui.section("Settled picks")
settled_table(tr)

# Earlier rules versions, newest first: their own picks as they were made, never re-scored at
# the current threshold.
for r in reversed(older):
    webui.section(period_label(r))
    st.caption(f"Value bets made while the threshold was {r.min_ev:.0%}, kept as they were: "
               f"counted from {webui.day(r.frozen_at)}, each match and outcome once, and not "
               f"re-scored at {cur.min_ev:.0%}.")
    old = webui.track_record(r.version, r.start)
    record_tiles(old)
    settled_table(old)
