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
fmt = webui.fmt()
st.markdown("Our fair odds against the best legal Indiana price for every match in the next "
            f"{webdata.HORIZON_DAYS} days.")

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


STALE_HOURS = 2  # a sharp price older than this is named in the card header
EDGE_HELP = ("Edge = our fair probability × the book's decimal price − 1. '≥ {m}' marks an "
             "edge at or above our {m} minimum; it is a 'value bet' only if the sharp price "
             "behind it was taken within 2 hours of the book's price. 'held' marks a bet on "
             "news hold.")


def card_table(rows: list[webdata.OutcomeRow], fair_help: str) -> str:
    m = f"{min_ev:.0%}"
    head = ("<tr><th>Outcome</th>"
            f'<th title="{webui.esc(fair_help)}">Fair odds</th><th>Best price</th>'
            f'<th>Book</th><th title="{webui.esc(EDGE_HELP.format(m=m))}">Edge</th></tr>')
    body = []
    for r in rows:
        price, book = ((webui.odds(r.best[0], fmt), webdata.book_name(r.best[1]))
                       if r.best else ("–", "no Indiana price yet"))
        tags = []
        if r.value_tag:
            tags.append(webui.badge("value bet" if r.is_pick else f"≥ {m}", "value"))
        if r.held:
            tags.append(webui.badge("held", "held"))
        edge = webui.pct(r.edge) + ("&nbsp;" + " ".join(tags) if tags else "")
        body.append(f"<tr><td>{webui.esc(r.label)}</td>"
                    f'<td class="num">{webui.odds(1 / r.p_fair, fmt)}</td>'
                    f'<td class="num">{price}</td><td>{webui.esc(book)}</td>'
                    f'<td class="num">{edge}</td></tr>')
    return f'<table class="of-odds">{head}{"".join(body)}</table>'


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
    why_this_price(m)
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

    st.markdown("**Injuries and absences considered**", help=(
        "Only facts that passed our checks are shown: FPL's official feed, ESPN, and Sports "
        "Mole previews where the quoted evidence names the player. No article text is "
        "reproduced."))
    cutoff = min(pd.Timestamp(board.now), pd.Timestamp(m["kickoff_utc"]))
    c1, c2 = st.columns(2)
    with c1:
        injury_list(m["home_id"], m["home"], cutoff)
    with c2:
        injury_list(m["away_id"], m["away"], cutoff)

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
    st.markdown("**Review agent**", help=(
        "Written weekly for the value bets current at that time; every number in it is "
        "checked against our database."))
    if picks is None or picks.empty:
        st.caption("No value bet on this match, so nothing to explain.")
    else:
        expl = picks["explanation"].dropna()
        if expl.empty:
            st.caption("No explanation yet: the review agent writes one each week for the "
                       "value bets current at that time.")
        for e in expl.unique():
            st.markdown(f"_{webui.md(e)}_")


FORM_HELP = "Last five results, latest first; scores are the team's goals first."


def why_this_price(m: pd.Series) -> None:
    """Fixed-template labeled lines from stored numbers (webdata.why_this_price): no LLM."""
    lines = webdata.why_this_price(board, m, credits, lambda x: webui.odds(x, fmt))
    if not lines:
        return
    cells = []
    for s in lines:
        text = webui.esc(s.text)
        if s.credits:
            src = ", ".join(webui.link(n, u) for n, u in s.credits)
            text += f' <span class="of-src">· source: {src}</span>'
        tip = f' title="{webui.esc(FORM_HELP)}"' if s.label == "Form" else ""
        cells.append(f'<div class="lbl"{tip}>{webui.esc(s.label)}</div>'
                     f'<div class="val">{text}</div>')
    st.markdown("**Why this price**")
    st.markdown(f'<div class="of-lines">{"".join(cells)}</div>', unsafe_allow_html=True)


def card(m: pd.Series) -> None:
    with st.container(border=True):
        rows = webdata.match_card(board, m, min_ev)
        head = (f'<div class="of-head"><span class="teams">{webui.esc(m["home"])} vs '
                f'{webui.esc(m["away"])}</span>'
                f'<span class="when">{webui.kickoff(m["kickoff_utc"])}</span></div>')
        if not rows:
            st.markdown(head + '<div class="of-meta">Not priced yet (no sharp price).</div>',
                        unsafe_allow_html=True)
            return
        pred = board.latest.loc[int(m["id"])]
        sharp, taken = webui.sharp_label(pred["sharp_source"]), pred["sharp_taken_at"]
        taken_ago = webui.age(taken, board.now)
        fair_help = f"Fair odds from {sharp}, margin removed; price taken {taken_ago}."
        stale = pd.isna(taken) or (
            pd.Timestamp(board.now) - pd.Timestamp(taken)).total_seconds() > STALE_HOURS * 3600
        if stale:
            head += (f'<div class="of-meta">Fair odds from a {sharp} price taken '
                     f"{taken_ago}</div>")
        st.markdown(head + card_table(rows, fair_help), unsafe_allow_html=True)
        with st.expander("Details"):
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
