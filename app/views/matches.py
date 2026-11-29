"""Matches: one card per upcoming match, by league."""

import html

import altair as alt
import pandas as pd
import streamlit as st

import webdata
import webui

st.title("Matches")
board = webui.board()
min_ev = webui.min_ev()
credits = webui.credits()
fmt = webui.odds_format_toggle()
# st.markdown, not st.caption: a caption fades everything in it, including the white badge
st.markdown(f"Our fair odds | the best price at a legal Indiana sportsbook (book) | edge. "
            f"{webui.badge(f'≥ {min_ev:.0%}', 'value')} marks an edge at or above our "
            f"{min_ev:.0%} minimum; it is a value bet only if the sharp price behind it is fresh "
            "(within 2 hours of the book price). "
            f"{webui.badge('held', 'held')} marks a bet on news hold.", unsafe_allow_html=True)

# Line-movement chart without color: the best price is a thick white line, our fair odds a
# dashed light-grey line, and each other book a grey shade plus a dash pattern (dash varies
# fastest, so 12 books get distinct pairs).
BEST_STYLE = ("#FFFFFF", [1, 0], 3.0)
FAIR_STYLE = ("#D4D4D4", [4, 3], 2.0)
BOOK_GREYS = ["#B0B0B0", "#8C8C8C", "#6E6E6E"]  # 8.9, 5.7 and 3.8:1 on the #0E0E0E background
BOOK_DASHES = [[1, 0], [8, 4], [2, 3], [10, 3, 2, 3]]
FAIR = "Our fair odds"

TRIGGER = {"status_change": "availability changed", "lineup_omission": "left out of the XI"}
STATUS = {"out": "out", "doubtful": "doubtful"}


def card_table(rows: list[webdata.OutcomeRow]) -> str:
    lines = ["| | Our fair odds | Best price (book) | Edge | |", "|---|---|---|---|---|"]
    for r in rows:
        best = (f"{webui.odds(r.best[0], fmt)} ({webdata.book_name(r.best[1])})"
                if r.best else "no Indiana price yet")
        tags = []
        if r.value_tag:
            tags.append(webui.badge("value bet" if r.is_pick else f"≥ {min_ev:.0%}", "value"))
        if r.held:
            tags.append(webui.badge("held", "held"))
        lines.append(f"| {html.escape(r.label)} | {webui.odds(1 / r.p_fair, fmt)} | "
                     f"{html.escape(best)} | "
                     f"{webui.pct(r.edge)} | {' '.join(tags)} |")
    return "\n".join(lines)


def movement_chart(match_id: int, outcome: str) -> None:
    h = webdata.line_history(board, match_id, outcome)
    if h.empty:
        st.caption("No price history yet.")
        return
    best = webdata.best_prices(board, match_id).get(outcome)
    best_name = webdata.book_name(best[1]) if best else None
    if best_name:
        h = h.assign(line=h["line"].replace(best_name, f"{best_name} (best price)"))
        best_name = f"{best_name} (best price)"
    books = sorted(n for n in h["line"].unique() if n not in (FAIR, best_name))
    styles = {n: (BOOK_GREYS[i % len(BOOK_GREYS)], BOOK_DASHES[i % len(BOOK_DASHES)], 1.5)
              for i, n in enumerate(books)}
    if FAIR in set(h["line"]):
        styles = {FAIR: FAIR_STYLE, **styles}
    if best_name:
        styles = {best_name: BEST_STYLE, **styles}
    domain = list(styles)
    # line samples (not dots) in the legend, so the dash pattern and width show there too
    legend = alt.Legend(title=None, symbolType="stroke", symbolSize=500)
    chart = alt.Chart(h).mark_line(
        point=alt.OverlayMarkDef(size=18, filled=True), interpolate="step-after").encode(
        x=alt.X("taken_at:T", title=None),
        y=alt.Y("decimal:Q", title="decimal odds", scale=alt.Scale(zero=False)),
        color=alt.Color("line:N", legend=legend, sort=domain,
                        scale=alt.Scale(domain=domain, range=[s[0] for s in styles.values()])),
        strokeDash=alt.StrokeDash("line:N", legend=legend, sort=domain, scale=alt.Scale(
            domain=domain, range=[s[1] for s in styles.values()])),
        # same field and legend in all three channels, so Vega-Lite merges them into one
        strokeWidth=alt.StrokeWidth("line:N", legend=legend, sort=domain, scale=alt.Scale(
            domain=domain, range=[s[2] for s in styles.values()])),
        tooltip=[alt.Tooltip("line:N", title="line"),
                 alt.Tooltip("taken_at:T", title="taken", format="%a %d %b %H:%M"),
                 alt.Tooltip("decimal:Q", title="decimal", format=".2f")],
    ).properties(height=260)
    st.altair_chart(chart, width="stretch")


def injury_list(team_id: str, team: str, cutoff) -> None:
    st.markdown(f"**{team}**")
    rows = webdata.injuries_as_of(board.injuries, team_id, cutoff, credits)
    if not rows:
        st.caption("No absences on record.")
        return
    for r in rows:
        bits = [STATUS[r["status"]]]
        if r["reason"]:
            bits.append(webui.md(r["reason"]))
        back = r["expected_return"]
        if back and back.lower() not in (r["reason"] or "").lower():
            bits.append(f"expected back: {webui.md(r['expected_return'])}")
        if r["importance"] == "key":
            bits.append("key player")
        src = ", ".join(f"[{n}]({u})" if u else n for n, u in r["credits"])
        st.markdown(f"- {webui.md(r['player'])}: {'; '.join(bits)} · source: {src}")


def details(m: pd.Series) -> None:
    mid = int(m["id"])
    prices = webdata.all_book_prices(board, mid)
    st.markdown("**Every book's latest price**")
    if prices.empty:
        st.caption("No prices yet.")
    else:
        st.dataframe(pd.DataFrame({
            "Book": prices["book"],
            m["home"]: [webui.odds(x, fmt) for x in prices["home"]],
            "Draw": [webui.odds(x, fmt) for x in prices["draw"]],
            m["away"]: [webui.odds(x, fmt) for x in prices["away"]],
            "Taken": [webui.age(t, board.now) for t in prices["taken_at"]],
        }), hide_index=True, width="stretch")

    st.markdown("**Line movement**")
    side = st.radio("Outcome", [m["home"], "Draw", m["away"]], horizontal=True,
                    key=f"side_{mid}", label_visibility="collapsed")
    movement_chart(mid, {m["home"]: "H", "Draw": "D", m["away"]: "A"}[side])

    st.markdown("**Injuries and absences considered**")
    cutoff = min(pd.Timestamp(board.now), pd.Timestamp(m["kickoff_utc"]))
    c1, c2 = st.columns(2)
    with c1:
        injury_list(m["home_id"], m["home"], cutoff)
    with c2:
        injury_list(m["away_id"], m["away"], cutoff)
    st.caption("Only facts that passed our checks are shown: FPL's official feed, ESPN, and "
               "Sports Mole previews where the quoted evidence names the player. No article "
               "text is reproduced.")

    holds = board.holds[board.holds["match_id"] == mid] if not board.holds.empty else None
    if holds is not None and not holds.empty:
        st.markdown("**News holds**")
        for h in holds.sort_values("event_at").itertuples():
            state = ("released " + webui.age(h.released_at, board.now)
                     if pd.notna(h.released_at) else "active")
            st.markdown(f"- {webui.md(h.player)} ({board.team_names.get(h.team_id, h.team_id)}): "
                        f"{TRIGGER.get(h.trigger, h.trigger)}, {webui.kickoff(h.event_at)}; "
                        f"{state}")

    picks = board.picks[board.picks["match_id"] == mid] if not board.picks.empty else None
    st.markdown("**Review agent**")
    if picks is None or picks.empty:
        st.caption("No value bet on this match, so nothing to explain.")
    else:
        expl = picks["explanation"].dropna()
        if expl.empty:
            st.caption("No explanation yet: the review agent writes one each week for the "
                       "value bets current at that time.")
        for e in expl.unique():
            st.markdown(f"_{webui.md(e)}_")


def why_this_price(m: pd.Series) -> None:
    """Fixed-template summary from stored numbers (webdata.why_this_price): no LLM, no API."""
    sentences = webdata.why_this_price(board, m, credits, lambda x: webui.odds(x, fmt))
    if not sentences:
        return
    parts = []
    for s in sentences:
        text = webui.md(s.text)
        if s.credits:
            src = ", ".join(f"[{webui.md(n)}]({u})" if u else webui.md(n) for n, u in s.credits)
            text = f"{text[:-1]} (source: {src})." if text.endswith(".") else text
        parts.append(text)
    st.markdown("**Why this price**  \n" + " ".join(parts))


def card(m: pd.Series) -> None:
    with st.container(border=True):
        st.markdown(f"#### {m['home']} vs {m['away']}")
        rows = webdata.match_card(board, m, min_ev)
        if not rows:
            st.caption(f"{webui.kickoff(m['kickoff_utc'])} · not priced yet (no sharp price).")
            return
        pred = board.latest.loc[int(m["id"])]
        st.caption(f"{webui.kickoff(m['kickoff_utc'])} · fair odds from "
                   f"{webui.sharp_label(pred['sharp_source'])} as of "
                   f"{webui.age(pred['sharp_taken_at'], board.now)}")
        st.markdown(card_table(rows), unsafe_allow_html=True)
        why_this_price(m)
        with st.expander("Details: all books, line movement, injuries"):
            details(m)


if board.matches.empty:
    st.info("No matches in the next 10 days.")
else:
    present = set(board.matches["league"])
    leagues = [c for c in webui.LEAGUES if c in present]
    tabs = st.tabs([webui.league_name(c) for c in leagues])
    for code, tab in zip(leagues, tabs, strict=True):
        with tab:
            for _, m in board.matches[board.matches["league"] == code].iterrows():
                card(m)
