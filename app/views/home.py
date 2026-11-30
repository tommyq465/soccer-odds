"""Home: the title page (hero, live status, how it works, next kickoffs, page buttons)."""

import streamlit as st

import webdata
import webhtml
import webui

STATUS_DAYS = 7  # "matches priced" counts kickoffs in the next 7 days
NEXT_N = 4  # kickoff cards shown

min_ev = webui.min_ev()
board = webui.board()
tr = webui.track_record()
fmt = webui.fmt()

st.html(webhtml.hero(
    "Soccer Fair Odds",
    "Fair moneyline odds for Europe's top five leagues, and the rare Indiana prices that "
    "beat them.",
    "Premier League · La Liga · Bundesliga · Serie A · Ligue 1"))

t = webdata.last_update(board)
n_bets = len(webdata.current_value_bets(board))
st.html(webhtml.tiles([
    webhtml.Tile("Value bets now", str(n_bets),
                 help=f"Indiana prices at least {min_ev:.0%} above our fair odds"),
    webhtml.Tile("Matches priced", str(webdata.priced_within(board, STATUS_DAYS)),
                 sub=f"kicking off in the next {STATUS_DAYS} days"),
    webhtml.Tile("Matches tracked", str(tr.fair_matches),
                 help="Finished matches with a fair price, counted since the rules were frozen",
                 sub=f"finished since {webdata.FREEZE:%d %b %Y}"),
    webhtml.Tile("Last updated", webui.age(t, board.now) if t is not None else "–",
                 sub=webui.updated_text().split(" (")[0] if t is not None else None),
]))

webui.section("How it works")
st.html(webhtml.steps([
    ("market", "Read the sharp market",
     "We start from Pinnacle, a bookmaker known for accurate prices (Kalshi when Pinnacle "
     "has none)."),
    ("margin", "Remove the bookmaker's margin",
     "The Shin method strips out the built-in profit, leaving fair probabilities and fair "
     "odds."),
    ("flag", "Compare the Indiana books",
     f"We check every legal Indiana sportsbook and flag prices {min_ev:.0%} or more above "
     "fair."),
]))

left, right = st.columns([3, 1.3], vertical_alignment="center")
with left:
    webui.section("Next kickoffs")
with right:
    webui.controls(updated=False)  # "Last updated" is already in the status strip
nxt = webdata.next_kickoffs(board, NEXT_N)
if not nxt:
    st.html(webhtml.empty("No matches", f"No matches in the next {webdata.HORIZON_DAYS} days."))
else:
    st.html(webhtml.kickoff_grid([webhtml.kickoff_card(
        webui.league_name(k["league"]), webui.kickoff(k["kickoff_utc"]), k["home"], k["away"],
        tuple(webui.odds(1 / k["probs"][o], fmt) for o in webdata.OUTCOMES)
        if k["probs"] else None)
        for k in nxt]))

with st.container(key="of_cta", horizontal=True):
    with st.container(key="of_cta_main", width="content"):
        st.page_link("views/value_bets.py", label="Value bets", icon=":material/paid:")
    st.page_link("views/matches.py", label="Matches", icon=":material/sports_soccer:")
    st.page_link("views/track_record.py", label="Track record", icon=":material/monitoring:")
