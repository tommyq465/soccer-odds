"""Matches: one card per upcoming match, by league."""

import altair as alt
import pandas as pd
import streamlit as st

import webdata
import webhtml
import webui

webui.header("Matches", "Our fair odds against the best legal Indiana price for every match "
             f"in the next {webdata.HORIZON_DAYS} days.")
board = webui.board()
min_ev = webui.min_ev()
credits = webui.credits()
fmt = webui.fmt()

# Line-movement chart without color: the best price is a thick white line, our fair odds a
# dashed light-grey line, and each other book a grey shade plus a dash pattern (dash varies
# fastest, so 12 books get distinct pairs).
BEST_STYLE = ("#F5F7FA", [1, 0], 2.0)
FAIR_STYLE = (webui.ACCENT, [4, 3], 1.5)  # the accent
BOOK_GREYS = ["#B3BCC7", "#8792A0", "#6B7684"]  # 9.4, 6.0 and 4.2:1 on the #0B0F14 page
BOOK_DASHES = [[1, 0], [8, 4], [2, 3], [10, 3, 2, 3]]
FAIR = "Our fair odds"

TRIGGER = {"status_change": "availability changed", "lineup_omission": "left out of the XI"}
STATUS = {"out": "out", "doubtful": "doubtful"}


STALE_HOURS = 2  # a sharp price older than this is named in the card header
EDGE_HELP = ("Edge = our fair probability × the book's decimal price − 1. '≥ {m}' marks an "
             "edge at or above our {m} minimum; it is a 'value bet' only if the sharp price "
             "behind it was taken within 2 hours of the book's price. 'held' marks a bet on "
             "news hold.")


def chips(rows: list[webdata.OutcomeRow], fair_help: str) -> list[webhtml.Chip]:
    """Value bet: solid lime chip tagged "value bet"; held: outlined, tagged "held"; an edge at
    or above MIN_EV whose sharp price is too old to make it a value bet: a pill with the edge."""
    out = []
    for r in rows:
        state = "held" if r.held else ("value" if r.is_pick else "")
        marker = ("held" if r.held else "value bet" if r.is_pick
                  else f"edge {webui.pct(r.edge)}" if r.value_tag else None)
        out.append(webhtml.Chip(
            label=r.label, fair=webui.odds(1 / r.p_fair, fmt),
            best=webui.odds(r.best[0], fmt) if r.best else None,
            book=webdata.book_name(r.best[1]) if r.best else None, state=state, marker=marker,
            fair_help=fair_help, prob=f"{r.p_fair:.0%}"))
    return out


def edge_line(rows: list[webdata.OutcomeRow]) -> None:
    m = f"{min_ev:.0%}"
    st.html(webhtml.edge_row("Edge", [(r.label, webui.pct(r.edge)) for r in rows],
                             EDGE_HELP.format(m=m)))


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
    legend = alt.Legend(title=None, symbolType="stroke", symbolSize=300)
    chart = alt.Chart(h).mark_line(
        point=alt.OverlayMarkDef(size=12, filled=True), interpolate="step-after").encode(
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
    webui.chart(chart)


def sub(title: str, help_text: str | None = None) -> None:
    """A small uppercase label over each part of the Details expander."""
    st.html(webhtml.label(title, help_text))


def injury_list(team_id: str, team: str, cutoff) -> None:
    st.html(f'<div class="of-sub">{webui.esc(team)}</div>')
    rows = webdata.injuries_as_of(board.injuries, team_id, cutoff, credits)
    if not rows:
        st.caption("No absences on record.")
        return
    out = []
    for r in rows:
        bits = [STATUS[r["status"]]]
        if r["reason"]:
            bits.append(r["reason"])
        back = r["expected_return"]
        if back and back.lower() not in (r["reason"] or "").lower():
            bits.append(f"expected back: {back}")
        if r["importance"] == "key":
            bits.append("key player")
        out.append((f"{r['player']}: {'; '.join(bits)}", r["credits"]))
    st.html(webhtml.items(out))


def details(m: pd.Series, rows: list[webdata.OutcomeRow]) -> None:
    mid = int(m["id"])
    edge_line(rows)
    why_this_price(m)
    prices = webdata.all_book_prices(board, mid)
    sub("Every book's latest price")
    if prices.empty:
        st.caption("No prices yet.")
    else:
        webui.table(pd.DataFrame({
            "Book": prices["book"],
            m["home"]: [webui.odds_value(x, fmt) for x in prices["home"]],
            "Draw": [webui.odds_value(x, fmt) for x in prices["draw"]],
            m["away"]: [webui.odds_value(x, fmt) for x in prices["away"]],
            "Taken": [webui.age(t, board.now) for t in prices["taken_at"]],
        }), {m["home"]: webui.ODDS, "Draw": webui.ODDS, m["away"]: webui.ODDS}, fmt)

    sub("Line movement")
    side = st.radio("Outcome", [m["home"], "Draw", m["away"]], horizontal=True,
                    key=f"side_{mid}", label_visibility="collapsed")
    movement_chart(mid, {m["home"]: "H", "Draw": "D", m["away"]: "A"}[side])

    sub("Injuries and absences considered", (
        "Only facts that passed our checks are shown: FPL's official feed, ESPN, and Sports "
        "Mole previews where the quoted evidence names the player. No article text is "
        "reproduced."))
    cutoff = min(pd.Timestamp(board.now), pd.Timestamp(m["kickoff_utc"]))
    # stacked, not side by side: the card is half the page wide
    injury_list(m["home_id"], m["home"], cutoff)
    injury_list(m["away_id"], m["away"], cutoff)

    holds = board.holds[board.holds["match_id"] == mid] if not board.holds.empty else None
    if holds is not None and not holds.empty:
        sub("News holds")
        out = []
        for h in holds.sort_values("event_at").itertuples():
            state = ("released " + webui.age(h.released_at, board.now)
                     if pd.notna(h.released_at) else "active")
            out.append((f"{h.player} ({board.team_names.get(h.team_id, h.team_id)}): "
                        f"{TRIGGER.get(h.trigger, h.trigger)}, {webui.kickoff(h.event_at)}; "
                        f"{state}", []))
        st.html(webhtml.items(out))

    picks = board.picks[board.picks["match_id"] == mid] if not board.picks.empty else None
    sub("Review agent", (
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
            st.html(webhtml.quote(e))


FORM_HELP = "Last five results, latest first; scores are the team's goals first."


def why_this_price(m: pd.Series) -> None:
    """Fixed-template labeled lines from stored numbers (webdata.why_this_price): no LLM."""
    lines = webdata.why_this_price(board, m, credits, lambda x: webui.odds(x, fmt))
    if not lines:
        return
    sub("Why this price")
    st.html(webhtml.lines([(s.label, s.text, s.credits, FORM_HELP if s.label == "Form" else None)
                           for s in lines]))


def countdown(ts) -> str:
    """'in 45 min', 'in 20 h', 'in 3 days', or 'kicked off'."""
    mins = (pd.Timestamp(ts) - pd.Timestamp(board.now)).total_seconds() / 60
    if mins <= 0:
        return "kicked off"
    if mins < 90:
        return f"in {mins:.0f} min"
    if mins < 48 * 60:
        return f"in {mins / 60:.0f} h"
    return f"in {mins / 1440:.0f} days"


def card(m: pd.Series) -> None:
    """The league is the tab and the day is the heading, so the card names only the time."""
    mid = int(m["id"])
    with st.container(border=True, key=f"mc_{mid}"):
        rows = webdata.match_card(board, m, min_ev)
        head = dict(league=f"{pd.Timestamp(m['kickoff_utc']):%H:%M} UTC",
                    kickoff=countdown(m["kickoff_utc"]), home=m["home"], away=m["away"])
        if not rows:
            st.html(webhtml.match_card(**head, chips=[], note="Not priced yet (no sharp price)."))
            return
        pred = board.latest.loc[mid]
        sharp, taken = webui.sharp_label(pred["sharp_source"]), pred["sharp_taken_at"]
        taken_ago = webui.age(taken, board.now)
        if pd.isna(taken):
            note = f"Fair odds from a {sharp} price of unknown age"
        elif (pd.Timestamp(board.now) - pd.Timestamp(taken)).total_seconds() > (
                STALE_HOURS * 3600):
            note = f"Fair odds from a {sharp} price taken {taken_ago}"
        else:
            note = None
        fair_help = f"Our fair odds: the {sharp} price, margin removed; taken {taken_ago}."
        probs = [(r.label, r.p_fair) for r in rows]
        st.html(webhtml.match_card(**head, chips=chips(rows, fair_help), note=note,
                                   probs=probs))
        with st.expander("Details"):
            details(m, rows)


DAY_KEY = "matches_day"
ALL_DAYS = "all"


def kickoff_day(ts):
    """The UTC date of a kickoff (kickoffs are shown in UTC on every page)."""
    return pd.Timestamp(ts).date()


def day_label(day, short: bool = True) -> str:
    """'Today', 'Tomorrow', or 'Fri 5 Dec' ('Friday 5 December' when not ``short``)."""
    today = pd.Timestamp(board.now).date()
    d = pd.Timestamp(day)
    if day == today:
        return "Today"
    if (day - today).days == 1:
        return "Tomorrow"
    return f"{d:%a} {d.day} {d:%b}" if short else f"{d:%A} {d.day} {d:%B}"


def day_picker(matches: pd.DataFrame):
    """All days, or one day with matches (with its count, every league). Returns the chosen
    date, or None for all days."""
    counts = matches["kickoff_utc"].map(kickoff_day).value_counts().sort_index()
    options = [ALL_DAYS, *counts.index]
    if st.session_state.get(DAY_KEY) not in options:  # that day has passed or has no matches
        st.session_state[DAY_KEY] = ALL_DAYS
    labels = {ALL_DAYS: f"All days ({len(matches)})",
              **{d: f"{day_label(d)} ({n})" for d, n in counts.items()}}
    choice = st.segmented_control("Day", options, key=DAY_KEY, required=True,
                                  format_func=labels.get, label_visibility="collapsed")
    return None if choice in (None, ALL_DAYS) else choice


def card_grid(ms: list) -> None:
    """Rows of two cards (one column on a phone; row by row keeps kickoff order)."""
    for i in range(0, len(ms), 2):
        cols = st.columns(2, gap="medium")
        for col, m in zip(cols, ms[i:i + 2], strict=False):
            with col:
                card(m)


if board.matches.empty:
    st.html(webhtml.empty("No matches", f"No matches in the next {webdata.HORIZON_DAYS} days."))
else:
    chosen = day_picker(board.matches)
    present = set(board.matches["league"])
    leagues = [c for c in webui.LEAGUES if c in present]
    # the same tabs whatever the day, so picking a day keeps the open league
    tabs = st.tabs([webui.league_name(c) for c in leagues], key="matches_league")
    for code, tab in zip(leagues, tabs, strict=True):
        with tab:
            ms = board.matches[board.matches["league"] == code].sort_values("kickoff_utc")
            days = ms["kickoff_utc"].map(kickoff_day)
            if chosen is not None:
                ms, days = ms[days == chosen], days[days == chosen]
                if ms.empty:
                    st.html(webhtml.empty(
                        f"No {webui.league_name(code)} matches {day_label(chosen).lower()}"
                        if day_label(chosen) in ("Today", "Tomorrow")
                        else f"No {webui.league_name(code)} matches on {day_label(chosen)}",
                        "Pick another day above, or All days."))
                    continue
                card_grid([m for _, m in ms.iterrows()])
                continue
            for day in days.unique():
                st.html(webhtml.day_heading(day_label(day, short=False)))
                card_grid([m for _, m in ms[days == day].iterrows()])
