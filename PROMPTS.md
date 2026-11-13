# Claude Code prompts — Soccer Fair-Odds Maker

Paste these into Claude Code in VS Code, one phase at a time.

## Before you start (about 15 minutes)

1. Make an empty project folder and unzip this kit into it. You should see `CLAUDE.md`, `PROMPTS.md` and
   `.claude/agents/` (three files). `.claude` is a hidden folder; press Cmd+Shift+. in Finder to see it.
2. Run `git init` in the folder and open it in VS Code.
3. Get the two free API keys you'll need:
   - football-data.org: register for the free tier.
   - The Odds API: free Starter plan, 500 credits/month.

   football-data.co.uk, Understat, ESPN, FPL, Kalshi and clubelo need no key.
4. For the AI agents in Phase 5, either get an Anthropic API key (pay-per-use, cents per week at this scale)
   or install Ollama to run a free local model.
5. Start Claude Code. Run `/memory` to confirm `CLAUDE.md` is loaded, and `/agents` to confirm the three
   subagents show up.

## Habits that make this go smoothly

- **Plan first.** Press Shift+Tab until plan mode is on before pasting each phase. Read the plan, then approve it.
- **One phase per session.** Run `/clear` between phases. `CLAUDE.md` reloads automatically, so nothing is lost.
- **Commit after each phase** (`git commit`) so you can roll back.
- **If Claude suggests a paid service, say no** and point it to the "Hard rules" in CLAUDE.md.
- **If a subagent doesn't run on its own,** ask for it by name: "Use the leakage-auditor subagent on this."

---

## Phase 0 — Project skeleton

```
Read CLAUDE.md. Set up the project skeleton it describes:
- pyproject.toml with the listed dependencies (install Playwright's Chromium too)
- the src/oddsmaker package layout and empty config/, reports/, docs/ folders
- .env.example with FOOTBALL_DATA_ORG_KEY, ODDS_API_KEY, DATABASE_URL, LLM_PROVIDER, LLM_MODEL,
  ANTHROPIC_API_KEY, MIN_EV
- .gitignore, plus ruff and pytest config
- config.py holding the league code map from CLAUDE.md
- SQLAlchemy models for every table in "Core tables", and a command that creates the SQLite database
- one smoke test
Don't fetch any data yet.
```

## Phase 1 — Historical data backfill

```
Build the historical ingest scripts:
1. ingest/football_data_uk.py — download 2017/18 through the current season for all five leagues
   from football-data.co.uk. Upsert results into matches and odds into odds_snapshots (source='fdcouk').
   Keep Pinnacle, Bet365, Betfair Exchange and Max/Avg odds; map closing columns to kind='closing'
   and the rest to kind='pre_close'.
2. ingest/understat.py — match xG for the same seasons via soccerdata, into match_xg.
3. teams.py — canonical team IDs plus the team_aliases table, so both sources map to the same teams.
   Print unmapped names instead of guessing.
4. jobs/validate.py — the checks the data-validator subagent describes, as a reusable script.
Run the backfill, then use the data-validator subagent and fix what it finds.
Finish with reports/data_report.md covering:
- matches per league-season
- % of matches with xG
- % with Pinnacle closing odds by season (tell me clearly if the Pinnacle columns go empty after mid-2025,
  and which closing columns we should fall back to)
```

## Phase 2 — Models and an honest backtest

```
Build baseline models and a walk-forward backtest:
1. models/dixon_coles.py — Dixon-Coles via penaltyblog, fit per league with time-decay weights.
   Make two versions, one on goals and one on xG. Each predicts P(home), P(draw), P(away).
2. models/elo.py — a simple Elo baseline. clubelo.com may be used as a seed or comparison.
3. backtest/walk_forward.py — for every round from 2020/21 onward, refit using only earlier matches
   and predict that round.
   - Score RPS, log loss and Brier, with calibration bins.
   - Compare against devigged Pinnacle closing odds (or the fallback closing columns) on the same matches.
4. reports/backtest.md with tables and a calibration plot (save PNGs in reports/).
Use the leakage-auditor subagent before reporting any results. If a model beats the closing line by a
wide margin, treat that as a leakage bug and investigate before telling me.
```

## Phase 3 — Pricing engine

```
Build src/oddsmaker/pricing/ exactly per "Pricing conventions" in CLAUDE.md:
- decimal/American conversion, implied probability, devig (multiplicative and Shin)
- fair odds, EV, quarter-Kelly with the 2% cap
- the blend and the value-bet rule, including the "check news" flag
Fit w and MIN_EV on 2020/21–2023/24 and evaluate on 2024/25 onward. Report ROI and CLV of the flagged bets,
with bootstrap confidence intervals, in reports/pricing.md.
Write pytest unit tests for every formula. Include this worked example: model 48/27/25 against book
+115/+230/+280 gives fair odds +108/+270/+300, home EV ≈ +3.2%, and full Kelly ≈ 2.8%.
Run the leakage-auditor subagent when done.
```

## Phase 4 — Live data

```
Build the live ingest jobs, each with --dry-run:
1. ingest/fixtures.py — matches in the next 10 days from football-data.org, cross-checked with ESPN's
   scoreboard. Handle postponements.
2. ingest/odds_api.py — The Odds API, following every rule in "The Odds API budget" in CLAUDE.md,
   including the credit guard and logging. Create config/bookmakers.yaml with pinnacle plus up to 9 US books.
   Use the books licensed in Indiana; look them up on the Indiana Gaming Commission site.
3. ingest/kalshi.py — use the public API to discover the soccer game series for our five leagues.
   Save home/draw/away yes-price midpoints and bid-ask spreads as odds_snapshots (source='kalshi').
   Skip markets whose spread is wider than 6 cents.
4. ingest/lineups.py — confirmed lineups from ESPN match summaries.
5. ingest/fpl_injuries.py — Premier League injury status from the FPL API.
6. jobs/price_upcoming.py — features -> model -> blend -> value bets, appended to predictions and picks.
Run each once for real, then use the data-validator and free-tier-guard subagents and fix their findings.
```

## Phase 5 — The three in-app AI agents

```
Build the LLM agents in src/oddsmaker/agents/, following "In-app LLM agents" in CLAUDE.md.

1. llm.py — one wrapper for every agent. Provider and model come from .env (anthropic or ollama).
   Output is JSON validated with pydantic, with retries and token/cost logging.

2. team_news.py — the team-news agent.
   - For matches in the next 48 hours, gather FPL injury data (EPL), ESPN lineups, and the pages listed in
     config/news_sources.yaml. Fetch those pages with Playwright: cached, polite, robots.txt respected.
   - First, propose free, scrape-friendly injury/team-news sources for each league and wait for my approval
     before adding them.
   - The LLM extracts one record per player: player, team, status (out/doubtful/available), reason,
     expected return, importance (key/rotation/fringe), source URL and confidence.
   - A deterministic function turns those records into a capped expected-goals adjustment per team
     (at most -15%) and stores them in injuries.
   - Records with confidence < 0.7 are flagged for my review, not applied.

3. data_qa.py — the data-QA agent.
   - Runs only when jobs/validate.py fails.
   - It proposes alias mappings for unknown team names and explains odds anomalies or missing results,
     writing reports/qa/<date>.md.
   - Alias matches with confidence >= 0.95 may be auto-applied and logged. Everything else waits for me.

4. review.py — the review agent.
   - Runs weekly. It reads CLV, RPS vs. market, calibration and the biggest misses, and writes
     reports/weekly/<date>.md.
   - It also writes one sentence explaining each current value bet, grounded in that match's feature values.
   - Reject and retry any output that contains a number not present in its input.

Add tests that run each agent on saved sample data with a mocked LLM. Report the estimated cost of one
week of agent runs with the configured model.
```

## Phase 6 — Automation

```
Automate the pipeline with GitHub Actions and move production data to Supabase (free tier):
- DATABASE_URL switches between local SQLite and Supabase Postgres. Write a one-time copy script for the
  historical data.
- Workflows (times in UTC):
  - Daily: fixtures sync, FPL injuries, Kalshi snapshot.
  - Early odds pull about 72 h before each round.
  - A "tick" workflow every 30 min that exits immediately unless a kickoff is 45–75 min away. If one is,
    it runs lineups, the team-news agent, the odds and Kalshi pulls, and price_upcoming.
  - Morning after each round: settle picks, compute CLV, refit models.
  - Weekly: the review agent.
- API keys go in GitHub Actions secrets. Jobs are idempotent and safe to re-run. A failed job opens a
  GitHub issue.
- Write docs/schedule.md listing every job, its trigger, its monthly Odds API credits and its estimated
  Actions minutes.
Then run the free-tier-guard subagent and fix its findings.
```

## Phase 7 — Website

```
Build the Streamlit site in app/. It reads only from the database.
- Top bar: league tabs, a state selector (config/state_books.yaml maps states to legal books, starting
  with Indiana), and an American/decimal odds toggle.
- "Best value" table: match, pick, our fair odds, best price + book, edge %, suggested stake.
- Match cards:
  - Home/draw/away rows with our odds | best price (book) | edge, and a green tag at or above MIN_EV.
  - An expander showing every book's price, a line-movement chart, the injuries applied, and the review
    agent's one-line explanation.
- Track record page: number of picks, ROI, average CLV and a calibration chart, from settled picks only.
- A "How it works" page explaining fair odds, edge and CLV in plain English.
- Footer on every page: 21+, 1-800-GAMBLER, "For information only, not betting advice."
Deploy to Streamlit Community Cloud with a read-only database user, and tell me the steps I need to do myself.
```

## Phase 8 — Submission polish

```
Prepare the project for class submission:
- A README with:
  - a Mermaid architecture diagram and setup steps
  - every data source and its free limit
  - each AI agent: what it does, its inputs/outputs, and why agents are used only for unstructured text
    while all math stays deterministic
- An evaluation section:
  - backtest RPS vs. the closing line
  - live CLV and ROI so far, with sample size
  - limitations: thin injury data outside the EPL, efficient markets, small samples
Run all three subagents one last time and fix anything they find.
```
