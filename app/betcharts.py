"""The My bets charts (Altair, drawn with the site theme through webui.chart). Numbers come from
pricing/my_bets.py; nothing is computed here but labels.

Colors: lime (webui.ACCENT) for actual results, grey for expected, red (webui.LOSS) only for
negative values; zero lines in a darker grey. Marks follow one spec: 2px lines with round ends,
dots of 8px+ with a 2px ring in the card color, bars at most 18px with 4px rounded ends,
gradient glows under lines (webui.fade), horizontal hairline grid only.
"""

from __future__ import annotations

import altair as alt
import pandas as pd

import webui

EXPECTED = "#8792A0"  # grey: the expected-profit line (6.0:1 on the page)
ZERO = "#6B7684"  # the zero line
CARD = "#141A21"  # the card behind the charts: the ring around dots
LABEL = "#C9D1DB"  # direct labels (text ink, never the series color)
ACTUAL = "Actual profit"
EXPECTED_LABEL = "Expected profit"
BAR_ROW = 34  # px per book in the bar charts
BAR = 18  # px bar thickness


def _zero(axis: str) -> alt.Chart:
    return alt.Chart(pd.DataFrame({"v": [0]})).mark_rule(color=ZERO, strokeWidth=1).encode(
        **{axis: "v:Q"})


def _pct_axis(**kw) -> alt.Axis:
    """Signed percent ticks, with a plain '0%' at zero."""
    return alt.Axis(format="+%", labelExpr="datum.value == 0 ? '0%' : datum.label", **kw)


def _sign_color(field: str) -> alt.Color:
    """Lime at or above zero, red below."""
    return alt.condition(f"datum.{field} < 0", alt.value(webui.LOSS), alt.value(webui.ACCENT))


def _money(v: float) -> str:
    return "$0" if round(v, 2) == 0 else f"{'+' if v > 0 else '−'}${abs(v):,.2f}"


def profit_chart(curve: pd.DataFrame, bets: pd.DataFrame) -> alt.LayerChart:
    """Running profit (lime line, a lime wash above zero and a red one below) against running
    expected profit (dashed grey), by date placed. Hovering anywhere snaps a crosshair to the
    nearest bet and shows both totals; the final total is labeled at the line's end."""
    info = bets.set_index("id")[["match", "pick", "result"]]
    d = curve.join(info, on="id")
    d["above"] = d["cum_profit"].clip(lower=0)
    d["below"] = d["cum_profit"].clip(upper=0)
    d["actual_text"] = d["cum_profit"].map(_money)
    d["expected_text"] = d["cum_expected"].map(_money)
    d["bet_text"] = d["profit"].map(_money)
    long = pd.concat([
        d.assign(line=ACTUAL, value=d["cum_profit"]),
        d.assign(line=EXPECTED_LABEL, value=d["cum_expected"]),
    ], ignore_index=True)
    domain = [ACTUAL, EXPECTED_LABEL]
    x = alt.X("placed_at:T", title=None,
              axis=alt.Axis(format="%d %b", tickCount=5, labelOverlap="greedy",
                            labelSeparation=8))
    y_axis = alt.Axis(format="$,.0f", title=None)

    wash = alt.Chart(d)
    # the signature glow: lime fading down to zero where you are up, red fading up where down
    above = wash.mark_area(color=webui.fade(webui.ACCENT, 0.38), interpolate="step-after").encode(
        x=x, y=alt.Y("above:Q", axis=y_axis), y2=alt.datum(0))
    below = wash.mark_area(color=webui.fade(webui.LOSS, 0.32, down=False),
                           interpolate="step-after").encode(x=x, y="below:Q", y2=alt.datum(0))

    legend = alt.Legend(title=None, symbolType="stroke", symbolSize=300, symbolStrokeWidth=2)
    lines = alt.Chart(long).mark_line(interpolate="step-after").encode(
        x=x, y=alt.Y("value:Q", axis=y_axis),
        color=alt.Color("line:N", sort=domain, legend=legend,
                        scale=alt.Scale(domain=domain, range=[webui.ACCENT, EXPECTED])),
        strokeDash=alt.StrokeDash("line:N", sort=domain, legend=legend,
                                  scale=alt.Scale(domain=domain, range=[[1, 0], [5, 4]])))

    # the crosshair: the nearest bet along x, one tooltip with both totals
    hover = alt.selection_point(fields=["id"], nearest=True, on="pointerover",
                                clear="pointerout", encodings=["x"], empty=False)
    catch = alt.Chart(d).mark_rule(opacity=0, strokeWidth=24).encode(
        x=x,
        tooltip=[alt.Tooltip("actual_text:N", title="Actual profit"),
                 alt.Tooltip("expected_text:N", title="Expected profit"),
                 alt.Tooltip("placed_at:T", title="Placed", format="%d %b %H:%M"),
                 alt.Tooltip("match:N", title="Match"), alt.Tooltip("pick:N", title="Pick"),
                 alt.Tooltip("result:N", title="Result"),
                 alt.Tooltip("bet_text:N", title="This bet")],
    ).add_params(hover)
    rule = alt.Chart(d).mark_rule(color=webui.AXIS_TEXT, strokeWidth=1).encode(
        x=x).transform_filter(hover)
    dots = alt.Chart(long).mark_circle(size=72, opacity=1, stroke=CARD, strokeWidth=2).encode(
        x=x, y="value:Q",
        color=alt.Color("line:N", legend=None,
                        scale=alt.Scale(domain=domain, range=[webui.ACCENT, EXPECTED])),
    ).transform_filter(hover)

    # the final total, at the end of the actual line
    last = d.tail(1)
    end_dot = alt.Chart(last).mark_circle(size=72, opacity=1, stroke=CARD, strokeWidth=2,
                                          color=webui.ACCENT).encode(x=x, y="cum_profit:Q")
    end_text = alt.Chart(last).mark_text(align="right", dx=-2, dy=-14, color=LABEL,
                                         fontSize=12, fontWeight=600).encode(
        x=x, y="cum_profit:Q", text="actual_text:N")

    return (_zero("y") + above + below + lines + rule + dots + end_dot + end_text + catch
            ).properties(height=280)


def clv_chart(roll: pd.DataFrame, bets: pd.DataFrame) -> alt.LayerChart:
    """One dot per bet with a closing line (lime, red when negative) and the rolling average,
    labeled at its end."""
    d = roll.join(bets.set_index("id")[["match", "pick", "book"]], on="id")
    d["clv_text"] = d["clv"].map(webui.pct)
    d["avg_text"] = d["rolling"].map(webui.pct)
    x = alt.X("n:Q", title="bet, in the order placed",
              axis=alt.Axis(format="d", tickMinStep=1, grid=False),
              scale=alt.Scale(domain=[0.5, max(len(d), 1) + 0.5], nice=False))
    y_axis = _pct_axis(title=None)
    d["above"] = d["rolling"].clip(lower=0)
    d["below"] = d["rolling"].clip(upper=0)
    base = alt.Chart(d)
    glow_up = base.mark_area(color=webui.fade(webui.ACCENT, 0.28)).encode(
        x=x, y=alt.Y("above:Q", axis=y_axis), y2=alt.datum(0))
    glow_down = base.mark_area(color=webui.fade(webui.LOSS, 0.28, down=False)).encode(
        x=x, y="below:Q", y2=alt.datum(0))
    line = base.mark_line(color=webui.ACCENT, strokeWidth=2.5).encode(
        x=x, y=alt.Y("rolling:Q", axis=y_axis))
    dots = base.mark_circle(size=90, opacity=0.95, stroke=CARD, strokeWidth=2).encode(
        x=x, y=alt.Y("clv:Q", axis=y_axis), color=_sign_color("clv"))
    tip = [alt.Tooltip("clv_text:N", title="CLV"),
           alt.Tooltip("avg_text:N", title=f"Average, last {min(len(d), 10)}"),
           alt.Tooltip("n:Q", title="Bet"),
           alt.Tooltip("placed_at:T", title="Placed", format="%d %b %H:%M"),
           alt.Tooltip("match:N", title="Match"), alt.Tooltip("pick:N", title="Pick"),
           alt.Tooltip("book:N", title="Book")]
    # a hit area much bigger than the dot, so it is easy to hover
    hits = base.mark_circle(size=600, opacity=0.001).encode(x=x, y="clv:Q", tooltip=tip)
    last = d.tail(1)
    end_text = alt.Chart(last).mark_text(align="right", dx=-2, dy=-14, color=LABEL,
                                         fontSize=12, fontWeight=600).encode(
        x=x, y="rolling:Q", text=alt.Text("avg_text:N"))
    return (glow_up + glow_down + _zero("y") + line + dots + end_text + hits
            ).properties(height=280)


def book_bars(table: pd.DataFrame, field: str, title: str) -> alt.LayerChart | None:
    """Horizontal bars of ``field`` (roi or clv_mean) per book, labeled with its number of
    bets; books without a value are left out. None when no book has one."""
    d = table.dropna(subset=[field]).copy()
    if d.empty:
        return None
    d["value"] = d[field].astype(float)
    d["label"] = [f"{k} · {n} bet{'s' * (n != 1)}" for k, n in zip(d["key"], d["bets"],
                                                                  strict=True)]
    d["text"] = d["value"].map(webui.pct)
    order = d["label"].tolist()  # the breakdown's order: most bets first
    y = alt.Y("label:N", sort=order, title=None,
              axis=alt.Axis(labelLimit=220, grid=False, labelPadding=8))
    tip = [alt.Tooltip("text:N", title=title), alt.Tooltip("key:N", title="Book"),
           alt.Tooltip("bets:Q", title="Bets"), alt.Tooltip("wins:Q", title="Won"),
           alt.Tooltip("losses:Q", title="Lost"),
           alt.Tooltip("clv_n:Q", title="Bets with CLV")]
    base = alt.Chart(d)
    # each bar brightens from zero to its tip: lime for positive values, red for negative
    up = base.transform_filter("datum.value >= 0").mark_bar(
        size=BAR, cornerRadiusEnd=4, color=webui.ramp(webui.ACCENT)).encode(y=y, tooltip=tip)
    down = base.transform_filter("datum.value < 0").mark_bar(
        size=BAR, cornerRadiusEnd=4, color=webui.ramp(webui.LOSS, toward_right=False)).encode(
        y=y, tooltip=tip)
    # the value at each bar's end: right of positive bars, left of negative ones
    pos = base.transform_filter("datum.value >= 0").mark_text(
        align="left", dx=6, color=LABEL, fontSize=12).encode(
        x="value:Q", y=y, text="text:N")
    neg = base.transform_filter("datum.value < 0").mark_text(
        align="right", dx=-6, color=LABEL, fontSize=12).encode(
        x="value:Q", y=y, text="text:N")
    # room for the labels beyond the longest bars
    lo, hi = min(d["value"].min(), 0.0), max(d["value"].max(), 0.0)
    pad = max(hi - lo, 0.02) * 0.25
    xs = alt.X("value:Q", title=title, axis=_pct_axis(grid=True),
               scale=alt.Scale(domain=[lo - pad * (lo < 0), hi + pad]))
    up, down = up.encode(x=xs, x2=alt.datum(0)), down.encode(x=xs, x2=alt.datum(0))
    return (_zero("x") + up + down + pos + neg).properties(height=BAR_ROW * len(d) + 40)
