# Soccer Fair-Odds Maker — project instructions

## What we're building
A tool that prices 3-way (home/draw/away) moneylines for the Premier League, La Liga,
Bundesliga, Serie A and Ligue 1. For every upcoming match it shows our fair odds, the best
available sportsbook price and which book offers it, and the expected value (edge). It updates
itself on a schedule and is shown on a simple website. This is a university Applied AI final project.

## Hard rules
- **Free data only.** Never add a paid API, paid plan or paid dataset. If something seems to need one, stop and ask.
- **One account per service.** Never create extra accounts or rotate keys to stretch free quotas.
- **Respect sites.** Check robots.txt and terms before scraping. Never scrape sportsbooks. Wait at least 3 s
  between HTML requests, send a descriptive User-Agent, cache responses, and scrape each HTML page at most once a day.
- **Secrets** live in `.env` (gitignored). Keep `.env.example` current.
- **Math is deterministic Python.** LLMs never produce probabilities, odds, EV or stakes.
- **No look-ahead.** Features for a match use only data timestamped before its kickoff. Backtests are walk-forward.
  Closing odds are for evaluation and CLV only, never model inputs.
- **Append-only history.** Never overwrite predictions or odds snapshots; store `created_at` and `model_version`.
- **The website never calls external APIs.** It only reads our database. Exception (2026-11-30): it writes
  to exactly one table, `my_bets` (the My bets page), through its own role `bets_writer` that can touch no
  other table (`docs/site.md` section 5).
- Prefer the stack below. Ask before adding a dependency outside it or changing the DB schema.

## Data sources (all free)
| Source | Used for | Access | Limits |
|---|---|---|---|
| football-data.co.uk | Historical results, shots, odds (Pinnacle `PS*`, closing `PSC*`, Betfair Exchange `BFE*`, `Max*`/`Avg*`, `B365*`) | CSV `https://www.football-data.co.uk/mmz4281/{season}/{div}.csv`, season like `2526` | None |
| Understat | Match xG | `soccerdata` package | Be polite, cache |
| football-data.org | Fixtures, results | REST v4, header `X-Auth-Token` | 10 req/min, delayed scores |
| ESPN site API | Fixtures, confirmed lineups | `https://site.api.espn.com/apis/site/v2/sports/soccer/{league}/scoreboard`, `.../summary?event={id}` | Undocumented; fail gracefully on schema changes |
| FPL API | Premier League injuries | `https://fantasy.premierleague.com/api/bootstrap-static/` (`status`, `news`, `chance_of_playing_next_round`) | None |
| The Odds API | Sportsbook + Pinnacle 1X2 odds | `/v4/sports/{key}/odds?markets=h2h&bookmakers=...` | 500 credits/month (see budget) |
| Kalshi | Frequent sharp-ish prices | Public market data, no key: `https://external-api.kalshi.com/trade-api/v2` | Discover soccer series via the API (e.g. `KXEPLGAME`) |
| clubelo.com | Elo baseline | CSV API `http://api.clubelo.com/{YYYY-MM-DD}` | None |

## League code map (verify each on first use)
| League | Ours | football-data.co.uk | Odds API | football-data.org | ESPN | soccerdata |
|---|---|---|---|---|---|---|
| Premier League | EPL | E0 | soccer_epl | PL | eng.1 | ENG-Premier League |
| La Liga | LALIGA | SP1 | soccer_spain_la_liga | PD | esp.1 | ESP-La Liga |
| Bundesliga | BUN | D1 | soccer_germany_bundesliga | BL1 | ger.1 | GER-Bundesliga |
| Serie A | SERIEA | I1 | soccer_italy_serie_a | SA | ita.1 | ITA-Serie A |
| Ligue 1 | LIGUE1 | F1 | soccer_france_ligue_one | FL1 | fra.1 | FRA-Ligue 1 |

## The Odds API budget (hard limit: 400 credits/month)
- Call the free `/v4/sports/{key}/events` first. Only fetch odds for leagues with kickoffs in the next 72 h.
- Use `markets=h2h` and `bookmakers=` with at most 10 keys, so each call costs 1 credit.
  The list lives in `config/bookmakers.yaml` (`pinnacle` + up to 9 US books).
- Pull once about 72 h before a round, then once about 60 min before each kickoff window (after lineups).
  The last pre-kickoff snapshot is the closing line.
- Log `x-requests-remaining` on every call. Refuse to call if remaining < 50 or projected monthly use > 400.
- Never use historical-odds endpoints (10x cost). History comes from football-data.co.uk.

## Stack
- Python 3.11+, `pyproject.toml` (build backend `hatchling`), `pytest`, `ruff`
- pandas, numpy, scipy, requests, SQLAlchemy 2.x, pydantic, python-dotenv, soccerdata, penaltyblog,
  matplotlib, playwright, pyyaml, anthropic, streamlit
- Database: SQLite (`data/odds.db`) locally; Supabase Postgres (free tier) in production via `DATABASE_URL`
- Scheduling: GitHub Actions cron (`.github/workflows/`, jobs in `docs/schedule.md`). Website: Streamlit.
- Postgres driver: `psycopg[binary]` (approved 2026-11-27); use Supabase's transaction-pooler URL.

## Layout
```
src/oddsmaker/
  config.py      # leagues, source codes, settings from .env
  db/            # SQLAlchemy models, session, schema creation
  teams.py       # canonical team IDs + alias resolution
  ingest/        # one module per source: fetch -> clean -> upsert
  features/      # pre-kickoff features (xG form, rest days, Elo, injuries)
  models/        # Dixon-Coles, Elo baseline, blending
  pricing/       # odds math, devig, EV, Kelly, value-bet rules
  agents/        # LLM agents: llm.py, team_news.py, data_qa.py, review.py
  backtest/      # walk-forward evaluation + reports
  jobs/          # entry points the scheduler runs
app/             # Streamlit site
config/          # bookmakers.yaml, news_sources.yaml, state_books.yaml
tests/  reports/  docs/  .github/workflows/
```

## Core tables
- `teams(id, name, league)`, `team_aliases(alias, source, team_id)`
- `matches(id, league, season, kickoff_utc, home_id, away_id, home_goals, away_goals, status)`
- `match_xg(match_id, home_xg, away_xg, source)`
- `odds_snapshots(match_id, source, bookmaker, kind, taken_at, home, draw, away, spread_home/draw/away)` with
  decimal odds and kind = opening | pre_close | live | closing (spreads in dollars, exchange prices only)
- `lineups(match_id, team_id, player, player_ref, position, starter, formation, source, taken_at)` (append-only)
- `injuries(match_id, team_id, player, status, reason, importance, source_url, confidence, applied, taken_at,
  expected_return, source)`; `source` = fpl | espn (converted by code) | team_news (LLM, Sports Mole only);
  `applied` = may be shown as fact (structured feeds: always; team_news: only if its evidence quote was found in
  the source and names the player; the quote itself is never stored)
- `news_holds(match_id, team_id, player, trigger, injury_id, lineup_taken_at, event_at, prediction_id,
  held_outcomes, sharp_source, sharp_taken_at, created_at, released_at, release_sharp_taken_at)`
- `predictions(id, match_id, created_at, model_version, p_model_h/d/a, p_sharp_h/d/a, p_final_h/d/a,
  sharp_source, sharp_taken_at, p_elo_h/d/a, p_dc_h/d/a)`; p_elo/p_dc are the components averaged into
  p_model, nullable (NULL before 2026-11-28), display only, never inputs (approved 2026-11-28)
- `picks(id, prediction_id, outcome, bookmaker, price, ev, stake_frac, sharp_source, sharp_taken_at, p_sharp,
  closing_price, clv, result, rules_version)` (the sharp price that judged the pick; rules_version v1/v2,
  NULL on picks before 2026-12-04 = v1, approved 2026-12-04)
- `my_bets(id, viewer, match_id, outcome, bookmaker, price, stake, placed_at, created_at, updated_at)`: the
  owner's own bets, the one table the site writes (approved 2026-11-30); edits and deletes allowed; viewer =
  "owner" for now; fair odds, edge, CLV, result and profit are derived on read (`pricing/my_bets.py`), never stored
- `pick_explanations(pick_id, sentence, model, created_at)` (append-only; weekly review's checked sentence per
  value bet, read by the site; approved 2026-11-28)
- Run state (Phase 6, approved 2026-11-27): `llm_usage` (one row per LLM call; Groq daily budget),
  `odds_api_usage` (x-requests-* per call; credit guard), `job_state(key, value, updated_at)` (team-news
  preview hashes, page-fetch dates, last runs, data-QA signature). GitHub runners keep no files.

## Pricing conventions
- Store decimal odds; convert to American only for display.
- Implied p = 1/decimal. Devig: Shin by default, multiplicative as an option.
- Fair American odds: if p >= 0.5, -100*p/(1-p); otherwise +100*(1-p)/p.
- Blend: p_final = w*p_model + (1-w)*p_sharp, with w fit on past seasons by minimizing RPS.
  p_sharp = devigged Pinnacle, falling back to the Kalshi midpoint when Pinnacle is missing.
- EV = p_final*decimal - 1. Value bet when EV >= `MIN_EV` (0.01 since rules v2; 0.03 in v1) and
  |p_final - p_sharp| <= 0.08.
  Larger gaps are flagged "check news", not bet.
- For value-bet decisions a sharp price may judge a book price only if taken within 2 h of it (Pinnacle,
  else a Kalshi midpoint within 2 h with spreads <= 6c, else no pick). Fair odds for display use the latest
  sharp price and store its age (`predictions.sharp_taken_at`). Exception to the freeze, 2026-11-19
  (`reports/pricing_notes.md`).
- News hold (exception 2, 2026-11-19): a value bet whose deciding sharp price predates key-player news for its
  match (status change, or a key player left out of a confirmed lineup) is held until a newer sharp price
  judges it. Holds only remove bets (`pricing/news_hold.py`).
- MIN_EV: `config/pricing.yaml` is authoritative (frozen); `.env` `MIN_EV` is ignored with a warning.
- Pricing rules versions (user decision 2026-12-04): v1 = MIN_EV 3%, frozen 2026-11-16; v2 = MIN_EV 1%,
  frozen 2026-12-04. Nothing else differs. Every new pick stores `picks.rules_version` (NULL = v1). The
  Track record counts each version's own picks from its own freeze date; never re-score old picks.
- Stake = 0.25 * Kelly, where Kelly = (b*p - (1-p))/b and b = decimal - 1. Cap at 2% of bankroll.
- Metrics: RPS (primary), log loss, Brier, calibration, CLV.

## In-app LLM agents (src/oddsmaker/agents/)
- All agents go through `llm.py`: `LLM_PROVIDER` (anthropic | ollama | groq) and `LLM_MODEL` from `.env`,
  JSON output validated with pydantic, retries, token and cost logging.
- Agents return JSON only. They never write to the database; a deterministic function validates and writes.
- Agents: team-news (injuries to structured data), data-QA (explains failed validations), review (weekly report
  and per-pick explanations). Never use LLM output when backtesting past matches.

## Workflow
- Build in the phase order in PROMPTS.md. Finish and test one phase before starting the next.
- At the start of every phase, read `docs/TODO.md` and handle any items due in that phase.
- Every ingest job is idempotent (upsert), has `--dry-run`, and logs row counts.
- Run `pytest` and `ruff check` before saying a phase is done.
- Subagents: use `leakage-auditor` after changes to features/, models/ or backtest/; use `data-validator` after
  changes to ingest/ or teams.py; use `free-tier-guard` before finishing any phase.
- Website footer on every page: 21+, 1-800-GAMBLER, "For information only, not betting advice."
