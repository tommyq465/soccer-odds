"""Sportsbooks: what a $100 bet costs at each legal Indiana book, measured against our fair odds
over the last 30 days of prices we already store (pricing/cost.py). Information only."""

import altair as alt
import pandas as pd
import streamlit as st

import webdata
import webhtml
import webui

webui.header("Sportsbooks", "What a $100 bet costs at each legal Indiana sportsbook, on "
             f"average, measured against our fair odds over the last {webdata.RANKING_DAYS} "
             "days.")
fmt = webui.fmt()
rank = webui.book_ranking()

st.html(webhtml.notice(
    "A bookmaker's margin is the cut built into its prices: the chances its odds imply for "
    "home, draw and away add up to more than 100%, and the extra is what the book expects to "
    "keep. The cost per $100 below compares each price with our fair odds instead, so it also "
    "counts prices that are better or worse than fair."))

if rank.empty:
    st.html(webhtml.empty("No prices to compare yet",
                          f"Book prices from the last {webdata.RANKING_DAYS} days appear here "
                          "once we have priced the matches they are for."))
else:
    first, last = rank.iloc[0], rank.iloc[-1]
    st.html(webhtml.tiles([
        webhtml.Tile("Cheapest on average", first["book"],
                     sub=f"{webui.cost_text(first['cost'])} per $100"),
        webhtml.Tile("Most expensive", last["book"],
                     sub=f"{webui.cost_text(last['cost'])} per $100"),
        webhtml.Tile("Difference", webui.cost_text(last["cost"] - first["cost"]),
                     "Extra cost of the same $100 bet at the most expensive book",
                     sub="per $100, on average"),
        webhtml.Tile("Prices compared", f"{int(rank['prices'].sum()):,}",
                     "One price = one book's odds on one outcome at one of our pulls",
                     sub=f"{int(rank['matches'].max())} matches"),
    ], compact=True))

    webui.section("Average cost of a $100 bet")
    d = rank.assign(
        label=[f"{b} · {n:,} prices" for b, n in zip(rank["book"], rank["prices"], strict=True)],
        text=rank["cost"].map(webui.cost_text),
        margin_text=rank["margin"].map(lambda v: f"{v:.1%}"),
        cheapest=[i == 0 for i in range(len(rank))])
    y = alt.Y("label:N", sort=d["label"].tolist(), title=None,
              axis=alt.Axis(labelLimit=260, grid=False, labelPadding=8))
    hi = max(float(d["cost"].max()), 0.0)
    x = alt.X("cost:Q", title="average cost per $100 bet",
              axis=alt.Axis(format="$,.2f", grid=True, tickCount=5),
              scale=alt.Scale(domain=[min(float(d["cost"].min()), 0.0), hi * 1.18 or 1]))
    tip = [alt.Tooltip("text:N", title="Cost per $100"), alt.Tooltip("book:N", title="Book"),
           alt.Tooltip("margin_text:N", title="Average margin"),
           alt.Tooltip("prices:Q", title="Prices compared", format=","),
           alt.Tooltip("matches:Q", title="Matches")]
    base = alt.Chart(d)
    # the cheapest book in lime, the others in grey; each bar brightens toward its tip
    best = base.transform_filter("datum.cheapest").mark_bar(
        size=20, cornerRadiusEnd=4, color=webui.ramp(webui.ACCENT)).encode(
        x=x, x2=alt.datum(0), y=y, tooltip=tip)
    rest = base.transform_filter("!datum.cheapest").mark_bar(
        size=20, cornerRadiusEnd=4, color=webui.ramp("#8792A0")).encode(
        x=x, x2=alt.datum(0), y=y, tooltip=tip)
    labels = base.mark_text(align="left", dx=6, color="#C9D1DB", fontSize=12,
                            fontWeight=600).encode(x=x, y=y, text="text:N")
    webui.chart((best + rest + labels).properties(height=40 * len(d) + 40))

    webui.section("Every book")
    table = pd.DataFrame({
        "Rank": range(1, len(rank) + 1),
        "Book": rank["book"],
        "Cost per $100": rank["cost"],
        "Margin": rank["margin"].map(lambda v: f"{v:.1%}"),
        "Prices compared": rank["prices"],
        "Matches": rank["matches"],
        "Pulls": rank["pulls"],
    })
    webui.table(table, {"Rank": webui.COUNT, "Cost per $100": webui.COST,
                        "Prices compared": webui.COUNT, "Matches": webui.COUNT,
                        "Pulls": webui.COUNT}, fmt, pinned="Rank",
                help={"Cost per $100": "Average of −(fair probability × decimal price − 1) × "
                                       "$100 over every price this book offered",
                      "Margin": "Average of (1/home + 1/draw + 1/away − 1): the book's built-in "
                                "cut",
                      "Prices compared": "One book's odds on one outcome at one of our pulls",
                      "Pulls": "Times we recorded this book's prices for a match"})
    _, books = webdata.load_books()
    missing = [webdata.book_name(b) for b in books if b not in set(rank["bookmaker"])]
    if missing:
        st.caption(f"No prices in the last {webdata.RANKING_DAYS} days, so not ranked: "
                   f"{', '.join(missing)}.")
    st.caption(f"Over the last {webdata.RANKING_DAYS} days of our price pulls, before kickoff, "
               "for every match we priced. Each price is compared with our fair odds from "
               "the last prediction made at or before it. These are averages if our fair odds "
               "are right; any single bet wins or loses its whole stake. For information only.")
