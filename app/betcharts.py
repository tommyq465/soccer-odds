"""The My bets charts (Altair, drawn with the site theme through webui.chart). Numbers come from
pricing/my_bets.py; nothing is computed here but labels.

Colors: lime (webui.ACCENT) for actual results, grey for expected, red (webui.LOSS) only for
negative values; zero lines in a darker grey.
"""

from __future__ import annotations

import altair as alt
import pandas as pd

import webui

EXPECTED = "#8792A0"  # grey: the expected-profit line (6.0:1 on the page)
ZERO = "#6B7684"  # the zero line
ACTUAL = "Actual profit"
EXPECTED_LABEL = "Expected profit"
BAR_ROW = 30  # px per book in the bar charts


def _zero(axis: str) -> alt.Chart:
    return alt.Chart(pd.DataFrame({"v": [0]})).mark_rule(color=ZERO, strokeWidth=1).encode(
        **{axis: "v:Q"})


def _pct_axis() -> alt.Axis:
    """Signed percent ticks, with a plain '0%' at zero."""
    return alt.Axis(format="+%", labelExpr="datum.value == 0 ? '0%' : datum.label")


def _sign_color(field: str) -> alt.Color:
    """Lime at or above zero, red below."""
    return alt.condition(f"datum.{field} < 0", alt.value(webui.LOSS), alt.value(webui.ACCENT))


def profit_chart(curve: pd.DataFrame, bets: pd.DataFrame) -> alt.LayerChart:
    """Running profit (lime) and running expected profit (dashed grey) by date placed."""
    info = bets.set_index("id")[["match", "pick", "result"]]
    d = curve.join(info, on="id")
    long = pd.concat([
        d.assign(line=ACTUAL, value=d["cum_profit"]),
        d.assign(line=EXPECTED_LABEL, value=d["cum_expected"]),
    ], ignore_index=True)
    domain = [ACTUAL, EXPECTED_LABEL]
    legend = alt.Legend(title=None, symbolType="stroke", symbolSize=300)
    lines = alt.Chart(long).mark_line(
        point=alt.OverlayMarkDef(size=14, filled=True), interpolate="step-after").encode(
        x=alt.X("placed_at:T", title="date placed"),
        y=alt.Y("value:Q", title="cumulative profit ($)", axis=alt.Axis(format="$,.0f")),
        color=alt.Color("line:N", sort=domain, legend=legend,
                        scale=alt.Scale(domain=domain, range=[webui.ACCENT, EXPECTED])),
        strokeDash=alt.StrokeDash("line:N", sort=domain, legend=legend,
                                  scale=alt.Scale(domain=domain, range=[[1, 0], [5, 4]])),
        tooltip=[alt.Tooltip("placed_at:T", title="placed", format="%d %b %H:%M"),
                 alt.Tooltip("match:N"), alt.Tooltip("pick:N"), alt.Tooltip("result:N"),
                 alt.Tooltip("profit:Q", title="this bet", format="$,.2f"),
                 alt.Tooltip("line:N", title="line"),
                 alt.Tooltip("value:Q", title="running total", format="$,.2f")],
    )
    return (_zero("y") + lines).properties(height=280)


def clv_chart(roll: pd.DataFrame, bets: pd.DataFrame) -> alt.LayerChart:
    """One dot per bet with a closing line (lime, red when negative) and the rolling average."""
    d = roll.join(bets.set_index("id")[["match", "pick", "book"]], on="id")
    x = alt.X("n:Q", title="bet, in the order placed", axis=alt.Axis(format="d", tickMinStep=1),
              scale=alt.Scale(domain=[0.5, max(len(d), 1) + 0.5], nice=False))
    y_axis = _pct_axis()
    base = alt.Chart(d)
    dots = base.mark_circle(size=40, opacity=0.75).encode(
        x=x, y=alt.Y("clv:Q", title="CLV", axis=y_axis), color=_sign_color("clv"),
        tooltip=[alt.Tooltip("n:Q", title="bet"),
                 alt.Tooltip("placed_at:T", title="placed", format="%d %b %H:%M"),
                 alt.Tooltip("match:N"), alt.Tooltip("pick:N"), alt.Tooltip("book:N"),
                 alt.Tooltip("clv:Q", title="CLV", format="+.1%"),
                 alt.Tooltip("rolling:Q", title="rolling average", format="+.1%")])
    line = base.mark_line(color=webui.ACCENT, strokeWidth=2).encode(
        x=x, y=alt.Y("rolling:Q", title="CLV", axis=y_axis))
    return (_zero("y") + dots + line).properties(height=280)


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
    y = alt.Y("label:N", sort=order, title=None, axis=alt.Axis(labelLimit=220))
    tip = [alt.Tooltip("key:N", title="book"), alt.Tooltip("bets:Q"),
           alt.Tooltip("wins:Q", title="won"), alt.Tooltip("losses:Q", title="lost"),
           alt.Tooltip("text:N", title=title), alt.Tooltip("clv_n:Q", title="bets with CLV")]
    base = alt.Chart(d)
    bars = base.mark_bar(height=14, cornerRadiusEnd=2).encode(
        y=y, color=_sign_color("value"), tooltip=tip)
    # the value at each bar's end: right of positive bars, left of negative ones
    pos = base.transform_filter("datum.value >= 0").mark_text(
        align="left", dx=6, color=webui.AXIS_TEXT, fontSize=12).encode(
        x="value:Q", y=y, text="text:N")
    neg = base.transform_filter("datum.value < 0").mark_text(
        align="right", dx=-6, color=webui.AXIS_TEXT, fontSize=12).encode(
        x="value:Q", y=y, text="text:N")
    # room for the labels beyond the longest bars
    lo, hi = min(d["value"].min(), 0.0), max(d["value"].max(), 0.0)
    pad = max(hi - lo, 0.02) * 0.25
    bars = bars.encode(x=alt.X("value:Q", title=title, axis=_pct_axis(),
                               scale=alt.Scale(domain=[lo - pad * (lo < 0), hi + pad])))
    return (_zero("x") + bars + pos + neg).properties(height=BAR_ROW * len(d) + 40)
