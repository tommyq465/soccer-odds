"""Matches: one card per upcoming match, by league."""

import altair as alt
import pandas as pd
import streamlit as st

import webdata
import webhtml
import webui
from oddsmaker.pricing import cost

webui.header("Matches", "Our fair odds against the best legal Indiana price for every match "
             f"in the next {webdata.HORIZON_DAYS} days.")
board = webui.board()
min_ev = webui.min_ev()
credits = webui.credits()
fmt = webui.fmt()

# Line movement: the best price is a bright white line and our fair odds a dashed lime line,
# each labeled at its end; every other book is a faint grey line (its name on hover), so the
# two lines that matter stand out.
BEST_COLOR, FAIR_COLOR, OTHER_COLOR = "#F5F7FA", webui.ACCENT, "#6B7684"
FAIR = "Our fair odds"
OTHERS = "Other books"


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
            fair_help=fair_help, prob=f"{r.p_fair:.0%}",
            cost=chip_cost(r), cost_help=COST_HELP if r.best else None))
    return out


COST_HELP = ("What a $100 bet at the best Indiana price costs on average if our fair odds "
             "are right: −(fair probability × decimal price − 1) × $100. A gain means the price "
             "is better than our fair odds.")


def chip_cost(r: webdata.OutcomeRow) -> str | None:
    """'costs $2.10 per $100' at the best price, or 'gains $3.40 per $100'."""
    if not r.best:
        return None
    c = cost.cost_per_100(r.p_fair, r.best[0])
    if c is None:
        return None
    if round(c, 2) == 0:
        return "costs $0.00 per $100"
    return f"costs ${c:,.2f} per $100" if c > 0 else f"gains ${-c:,.2f} per $100"


def cost_table(m: pd.Series) -> None:
    """Every Indiana book's cost of a $100 bet on each outcome; the cheapest per outcome marked."""
    c = webdata.book_costs(board, int(m["id"]))
    sub("What a $100 bet costs", COST_HELP + " The cheapest book for each outcome is marked.")
    if c.empty:
        st.caption("No Indiana prices yet.")
        return
    names = {"H": m["home"], "D": "Draw", "A": m["away"]}
    df = pd.DataFrame({"Book": [webdata.book_name(b) for b in c.index],
                       **{names[o]: c[o].astype(float).to_numpy() for o in c.columns}})
    webui.table(df, {names[o]: webui.COST for o in c.columns}, fmt,
                lowest=tuple(names[o] for o in c.columns))
    st.caption("Averages if our fair odds are right; any single bet wins or loses its stake.")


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
    best_book = webdata.book_name(best[1]) if best else None
    best_role = f"Best price · {best_book}" if best_book else None
    h = h.assign(role=[FAIR if n == FAIR else best_role if n == best_book else OTHERS
                       for n in h["line"]],
                 price=[webui.odds(v, fmt) for v in h["decimal"]])
    domain = [r for r in (best_role, FAIR, OTHERS) if r in set(h["role"])]
    look = {best_role: (BEST_COLOR, [1, 0], 2.5), FAIR: (FAIR_COLOR, [5, 4], 2),
            OTHERS: (OTHER_COLOR, [1, 0], 1.25)}
    legend = alt.Legend(title=None, symbolType="stroke", symbolSize=300)

    def scale(i: int) -> alt.Scale:
        return alt.Scale(domain=domain, range=[look[r][i] for r in domain])

    x = alt.X("taken_at:T", title=None,
              axis=alt.Axis(format="%d %b %H:%M", tickCount=4, labelOverlap="greedy"))
    y = alt.Y("decimal:Q", title="decimal odds", scale=alt.Scale(zero=False, padding=12))
    tip = [alt.Tooltip("price:N", title="Price"), alt.Tooltip("line:N", title="Line"),
           alt.Tooltip("taken_at:T", title="Taken", format="%a %d %b %H:%M")]
    base = alt.Chart(h)
    lines = base.mark_line(interpolate="step-after").encode(
        x=x, y=y, detail="line:N",
        color=alt.Color("role:N", sort=domain, legend=legend, scale=scale(0)),
        strokeDash=alt.StrokeDash("role:N", sort=domain, legend=legend, scale=scale(1)),
        strokeWidth=alt.StrokeWidth("role:N", sort=domain, legend=legend, scale=scale(2)),
        opacity=alt.condition(alt.datum.role == OTHERS, alt.value(0.55), alt.value(1)))
    # each price as a point to hover (a large, invisible target)
    hits = base.mark_circle(size=300, opacity=0.001).encode(x=x, y=y, tooltip=tip)
    # the latest best price and fair odds, labeled at the end of their lines
    ends = h[h["role"].isin([best_role, FAIR])].groupby("role").tail(1)
    end_dots = alt.Chart(ends).mark_circle(size=64, opacity=1, stroke="#141A21",
                                           strokeWidth=2).encode(
        x=x, y=y, color=alt.Color("role:N", legend=None, scale=scale(0)))
    end_text = alt.Chart(ends).mark_text(align="right", dx=-4, dy=-12, fontSize=12,
                                         fontWeight=600, color="#C9D1DB").encode(
        x=x, y=y, text="price:N")
    webui.chart((lines + end_dots + end_text + hits).properties(height=260))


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
    cost_table(m)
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
        cheap = webdata.cheapest_book(webdata.book_costs(board, mid))
        foot = (f"Cheapest book for this match: {webdata.book_name(cheap[0])}, "
                f"{webui.cost_text(cheap[1])} per $100 on average" if cheap else None)
        st.html(webhtml.match_card(**head, chips=chips(rows, fair_help), note=note,
                                   probs=probs, foot=foot,
                                   foot_help="Averaged over home, draw and away; see Details "
                                             "for every book."))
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
