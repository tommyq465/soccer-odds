"""Matches: one card per upcoming match, by league."""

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
st.caption(f"Our fair odds | the best price at a legal Indiana sportsbook (book) | edge. "
           f":green-badge[≥ {min_ev:.0%}] marks an edge at or above our {min_ev:.0%} minimum; "
           "it is a value bet only if the sharp price behind it is fresh (within 2 hours of "
           "the book price). :orange-badge[held] marks a bet on news hold.")

TRIGGER = {"status_change": "availability changed", "lineup_omission": "left out of the XI"}
STATUS = {"out": "out", "doubtful": "doubtful"}


def card_table(rows: list[webdata.OutcomeRow]) -> str:
    lines = ["| | Our fair odds | Best price (book) | Edge | |", "|---|---|---|---|---|"]
    for r in rows:
        best = (f"{webui.odds(r.best[0], fmt)} ({webdata.book_name(r.best[1])})"
                if r.best else "no Indiana price yet")
        tags = []
        if r.value_tag:
            tags.append(f":green-badge[{'value bet' if r.is_pick else f'≥ {min_ev:.0%}'}]")
        if r.held:
            tags.append(":orange-badge[held]")
        lines.append(f"| {r.label} | {webui.odds(1 / r.p_fair, fmt)} | {best} | "
                     f"{webui.pct(r.edge)} | {' '.join(tags)} |")
    return "\n".join(lines)


def movement_chart(match_id: int, outcome: str) -> None:
    h = webdata.line_history(board, match_id, outcome)
    if h.empty:
        st.caption("No price history yet.")
        return
    chart = alt.Chart(h).mark_line(point=True, interpolate="step-after").encode(
        x=alt.X("taken_at:T", title=None),
        y=alt.Y("decimal:Q", title="decimal odds", scale=alt.Scale(zero=False)),
        color=alt.Color("line:N", title=None),
        strokeDash=alt.condition(alt.datum.line == "Our fair odds", alt.value([4, 3]),
                                 alt.value([1, 0])),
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
        st.markdown(card_table(rows))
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
