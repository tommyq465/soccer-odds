"""How it works: the ideas behind the numbers, in plain English."""

import streamlit as st

import webui

min_ev = webui.min_ev()

webui.header("How it works", "We price the home win, draw and away win of every upcoming "
             "Premier League, La Liga, Bundesliga, Serie A and Ligue 1 match, several times a "
             "day, and compare our prices with the sportsbooks that are legal in Indiana.")
# an article column about 70 characters wide (.st-key-of_article in app/static/site.css)
article = st.container(key="of_article")
article.markdown(f"""

### Fair odds
Odds are a price for a probability. If an outcome has a 50% chance, the fair price is even
money: decimal 2.00, or +100 in American odds. A 25% chance is fair at 4.00 (+300). **Our fair
odds** are the odds with no bookmaker profit built in, so a bet at exactly those odds would
break even in the long run.

### Removing the bookmaker's margin
Bookmakers price every outcome a little short. Add up the probabilities implied by their odds
(1 ÷ decimal odds) and you get more than 100%, often 104% to 108%. The extra is their margin.
To get fair probabilities we start from **Pinnacle**, a bookmaker known for very accurate
prices and a small margin, and take the margin out with the **Shin method**. Shin assumes the
margin is not spread evenly: bookmakers protect themselves most on long shots, so long shots
lose a bit more of their price than favourites do. When Pinnacle has no price we use the
midpoint of **Kalshi**, a regulated exchange, which has no margin to remove.

### Edge
Edge is how much a sportsbook's price pays above our fair odds:
**edge = our probability × the book's decimal odds − 1**. A 40% chance offered at 2.70 has an
edge of 0.40 × 2.70 − 1 = +8%. We call it a **value bet** only when the edge is at least
{min_ev:.0%} and the sharp price behind it was taken within 2 hours of the book's price
(prices move, and a stale comparison creates fake edges). The suggested stake is a quarter of
the Kelly stake, capped at 2% of bankroll: Kelly is the bet size that grows a bankroll fastest
if the probabilities are right, and a quarter of it leaves a wide margin for when they are not.

On a match card, a **≥ {min_ev:.0%}** tag marks an edge at or above that minimum even when the
sharp price is too old to call it a value bet, and **held** marks a value bet on news hold (see
the team-news agent below).

### Closing-line value (CLV)
The last price before kickoff, the **closing line**, is the market's best estimate, because it
has absorbed all the news and money. CLV compares the price we flagged with the fair
probability at the close: **CLV = our price × closing fair probability − 1**. Beating the close
on average is the best early sign of real skill. Win/loss results take hundreds of bets to
separate skill from luck; CLV shows up much sooner.

### Why our own model has zero weight
We built statistical models (Elo ratings and a Dixon-Coles goals model) and tested them on
past seasons, always predicting each match only from games played before it. Our fair price
blends the model with the sharp market: *fair = w × model + (1 − w) × market*. We chose w the
way we said we would, on the 2020/21 to 2023/24 seasons, and the best value was **w = 0**: the
models did not add accuracy on top of Pinnacle. So today our fair odds are Pinnacle's odds with
the margin removed, and the value comes from finding Indiana books that are slower or more
generous than the sharp market. We froze these rules on 16 November 2026 so later results
cannot tempt us to tweak them; the Track record page counts only picks made after that date.

### The AI agents
AI language models help with words, never with numbers. Every probability, price, edge and
stake on this site comes from ordinary, testable code. The agents return structured data,
code checks it, and only code writes to our database.

- **Team-news agent:** reads the team-news section of Sports Mole match previews and turns it
  into a list of players who are out or doubtful. Each fact must come with a short quote, and
  we show it only if that quote really appears in the preview and names the player. Premier
  League injuries from the official Fantasy Premier League feed are converted by code, with no
  AI involved. If a key player's status changes after the sharp price we used, any value bet on
  that match is put **on hold** until a newer sharp price confirms it.
- **Data-quality agent:** when our daily data checks fail, it explains in plain English what
  looks wrong and where to look. It never changes data.
- **Review agent:** writes the weekly summary and a one-sentence explanation of each value
  bet. Every number it writes is checked against our database before it is used.

### Where the data comes from
Results and fixtures: football-data.org and football-data.co.uk. Odds: The Odds API (Indiana
books and Pinnacle) and Kalshi. Team news: Fantasy Premier League, ESPN and Sports Mole, each
credited where its facts appear. This website reads only our own database and never contacts
these services itself.
""")
