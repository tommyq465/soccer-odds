# Soccer Fair-Odds Maker

A university Applied AI final project. For every upcoming match in the Premier League, La Liga, Bundesliga,
Serie A and Ligue 1, it prices the 3-way moneyline (home / draw / away). It shows our fair odds, the best
price at seven US sportsbooks (Indiana feeds) and which book has it, and the expected value of betting there. GitHub
Actions updates it on a schedule, Supabase stores the data, and a Streamlit site shows it.

**The honest headline:** no model we built beat the closing line. The best one, an Elo rating, scores 0.0061
RPS worse than devigged closing odds over 11,234 matches (95% CI +0.0051 to +0.0071). The blend weight fit
on 2020/21–2023/24 is therefore **w = 0**: our fair odds are the devigged sharp price (Pinnacle, else
Kalshi), and a "value bet" is simply a US book's price that sits above that sharp price. Such bets are rare.
None has been made since the rules were frozen on 2026-11-16 (as of 2026-11-28).

**Live site:** https://soccer-odds-b3glaxh7zcyjwp5zylfb2g.streamlit.app. It's **invite-only** (the course
professor and TA). It shows injury facts extracted from Sports Mole previews, whose terms allow only
personal, private, non-commercial use, and ESPN's terms for public display were never checked. Keeping the app
private keeps the project within those terms. Making it public would need a new decision
([docs/sources.md, "Website display"](docs/sources.md#website-display-phase-7-owner-decision-2026-11-28)).

Footer on every page: 21+, 1-800-GAMBLER. For information only, not betting advice.

Unless a number below says otherwise, it comes from a file in [reports/](reports/), with the date it
was measured. Live numbers come from [reports/live_2026-11-28.md](reports/live_2026-11-28.md): read-only
queries against the production database at 2026-11-28 21:36 UTC.

## Contents

- [How it works](#how-it-works)
- [Data sources](#data-sources)
- [Setup](#setup)
- [AI in this project](#ai-in-this-project)
- [Evaluation](#evaluation)
- [Limitations](#limitations)
- [Repository layout](#repository-layout)

## How it works

```mermaid
flowchart LR
  subgraph Sources["Free data sources"]
    FDO["football-data.org<br/>fixtures, results"]
    ESPN["ESPN site API<br/>fixtures, lineups, rosters"]
    FPL["FPL API<br/>EPL injuries, squads"]
    ODDS["The Odds API<br/>Pinnacle + US books"]
    KAL["Kalshi<br/>exchange prices"]
    SM["Sports Mole<br/>match previews"]
  end
  FDCO["football-data.co.uk<br/>history CSVs (manual)"]

  subgraph GHA["GitHub Actions (cron)"]
    TICK["tick, every 30 min<br/>lineups, pre-close odds, pricing"]
    EARLY["early-odds, every 6 h<br/>opening odds, pricing"]
    DAILY["daily<br/>fixtures, injuries, team news, validate"]
    SETTLE["settle<br/>results, CLV, refit"]
    WEEKLY["weekly<br/>review report"]
  end

  subgraph AI["Groq agents (gpt-oss-120b)"]
    TN["team-news agent"]
    QA["data-QA agent"]
    RV["review agent"]
  end

  DB[("Supabase Postgres")]
  SITE["Streamlit site<br/>read-only role, invite-only"]

  ODDS --> TICK & EARLY
  KAL --> TICK & EARLY & DAILY
  ESPN --> TICK & DAILY
  FDO --> DAILY & SETTLE
  FPL --> DAILY
  SM --> TN
  DAILY --- TN
  DAILY --- QA
  WEEKLY --- RV
  TICK & EARLY & DAILY & SETTLE & WEEKLY --> DB
  FDCO -.->|local backfill, copied once| DB
  DB --> SITE
```

- **Pricing** (`jobs/price_upcoming.py`): devig the sharp price with Shin's method, blend
  p_final = w·p_model + (1−w)·p_sharp with the frozen w = 0, then compute EV = p_final × book price − 1.
  A value bet needs EV ≥ 1% (pricing rules v2 since 2026-12-04; v1 used 3%), a sharp price taken within
  2 hours of the book price, and no key-player news since that sharp price (a news hold). Stake: quarter Kelly, capped at 2% of bankroll.
- **The website never calls an external API.** It reads only the database, through a SELECT-only role.
- History is append-only: predictions and odds snapshots are never overwritten. Each row stores
  `created_at` and `model_version`.

## Data sources

All free. robots.txt and terms for each source are recorded in [docs/sources.md](docs/sources.md).
Sportsbooks themselves are never scraped.

| Source | Used for | Free limit | Terms condition / note |
|---|---|---|---|
| [football-data.co.uk](https://www.football-data.co.uk) | 2017/18 onward: results, shots, odds (Pinnacle `PS*`/`PSC*`, Betfair Exchange, market max/average, Bet365) for the backtest | none stated | "private individuals only, NOT commercial or data training products using automated bots". Downloads are **manual only** (no scheduled job), cached, 3 s apart. **Pinnacle closing columns end in January 2026** (last match 2026-01-04 to 2026-01-14 depending on league, [reports/data_report.md](reports/data_report.md)); later matches are benchmarked against the market-average closing line. |
| Understat (via `soccerdata`) | match xG | unknown | Terms not read: the site has been down since 2026-11-13 and must be checked before any ingest. **Down**: maintenance page since 2026-11-13. No xG model until it returns (only football-data.co.uk's 500 xG rows for 2026/27 exist). |
| [football-data.org](https://www.football-data.org) | fixtures, results | 10 calls/min | Clause 7.1: the site shows **"Football data provided by the Football-Data.org API"**. One key per application; keys never in the repo. |
| ESPN site API | fixtures, confirmed lineups, rosters (squad check), injuries JSON | undocumented | Fails gracefully on schema changes. The injuries feed has returned empty lists so far. |
| FPL API | Premier League injuries and squads | none stated | Official public endpoint, one call per run. Terms not read. |
| [The Odds API](https://the-odds-api.com) | Pinnacle + 7 US books, 1X2 | 500 credits/month; our hard budget is 400 | `markets=h2h`, ≤ 10 bookmakers = 1 credit per call. The guard refuses calls when remaining < 50 or projected use > 400. Historical-odds endpoints are never used. |
| [Kalshi](https://kalshi.com) | sharp-price fallback (exchange midpoint) | no published number for unauthenticated reads | Public market data, no key. We read prices only. No terms page read for reuse of market data. |
| [Sports Mole](https://www.sportsmole.co.uk/football/preview/) previews | team news for all five leagues (read by the LLM) | n/a | Terms: personal, private, non-commercial use. We store **only extracted facts and the page URL** (never article text, reason ≤ 80 chars), **credit Sports Mole with a link** wherever a fact appears, load each page at most once a day 3 s apart, and keep the site private. |

clubelo.com is listed in the project plan, but our Elo baseline is self-contained and doesn't use it.

## Setup

To reproduce it you need Python 3.11+, git, and free accounts at football-data.org, The Odds API,
Groq, Supabase, GitHub and Streamlit Community Cloud. Use one account per service.

1. **Install.**
   ```bash
   git clone https://github.com/tommyq465/soccer-odds.git && cd soccer-odds
   python -m venv .venv && source .venv/bin/activate      # Windows: .venv\Scripts\activate
   pip install -e ".[dev]"
   python -m playwright install chromium                   # team-news page fetches
   ```
2. **Keys.** Copy [.env.example](.env.example) to `.env` (gitignored) and fill in `FOOTBALL_DATA_ORG_KEY`,
   `ODDS_API_KEY` and `GROQ_API_KEY`. For a free local LLM, set `LLM_PROVIDER=ollama` instead and run
   [Ollama](https://ollama.com). `DATABASE_URL` defaults to local SQLite (`data/odds.db`).
3. **History and backtest (local).**
   ```bash
   oddsmaker-init-db
   python -m oddsmaker.ingest.football_data_uk           # manual, cached, polite
   python -m oddsmaker.jobs.validate
   python -m oddsmaker.backtest.walk_forward && python -m oddsmaker.backtest.report
   python -m oddsmaker.backtest.pricing_backtest         # writes reports/pricing.md
   ```
   Every ingest job takes `--dry-run`.
4. **Supabase.** Create a free project with the Data API off. Copy its **transaction pooler**
   connection string (port 6543; GitHub runners are IPv4-only), put it in `SUPABASE_DATABASE_URL`,
   and run `oddsmaker-copy-to-postgres` once to copy the local history up.
5. **GitHub Actions secrets** (Settings → Secrets and variables → Actions): `DATABASE_URL` (the pooler
   URL), `ODDS_API_KEY`, `FOOTBALL_DATA_ORG_KEY`, `GROQ_API_KEY`. The five workflows in
   [.github/workflows/](.github/workflows/) then run on their own. Triggers, credits, tokens and minutes per
   job: [docs/schedule.md](docs/schedule.md).
6. **Read-only site user and Streamlit.** Create the `site_reader` role, test it with
   `python app/check_readonly.py`, deploy `app/streamlit_app.py` on Streamlit Community Cloud with the
   role's URL in its Secrets, and set sharing to "Only specific people". Step by step:
   [docs/site.md](docs/site.md). Locally: `streamlit run app/streamlit_app.py`.

Tests: `pytest` (210 tests on 2026-11-28, no network needed) and `ruff check .`.

## AI in this project

AI was used in two separate ways: Claude Code subagents checked the code while it was built, and three
in-app agents read text in production.

### Claude Code subagents (building it)

Defined in [.claude/agents/](.claude/agents/). They are read-only reviewers: they cite file:line, and fixes
are made separately.

| Subagent | What it checks | A real problem it caught |
|---|---|---|
| **leakage-auditor** | Look-ahead bias: every feature and fit uses only data from before kickoff; walk-forward refits; closing odds used only for evaluation; no tuning on test seasons | 2026-11-19: live value-bet decisions compared a fresh book price with Pinnacle's price however old it was. A days-old opening price measures line movement, not value. Fix: a sharp price may judge a book price only if taken within 2 h of it ("Exception 1" in [reports/pricing_notes.md](reports/pricing_notes.md)). Earlier, on 2026-11-16, it found no leakage in the backtest and flagged that switching the devig method after seeing test-season results made those seasons not fully out-of-sample. That is why the rules were frozen. |
| **data-validator** | Row counts, missing matches, unmapped team names, impossible odds and overrounds, duplicates, xG coverage, live schedule windows | Phase 6: team-news and ESPN injuries are a per-team change log, so reading injuries by `match_id` would drop an absence that started before the fixture. The site now reads them by team, as of kickoff (`webdata.injuries_as_of`). |
| **free-tier-guard** | Paid services, Odds API credit use, scraping etiquette, call patterns, committed secrets | Phase 5 (F2): the Groq daily token guard summed a local log file, which is empty on every fresh GitHub runner, so it would always see 0 tokens used. Fixed with the `llm_usage` table. Phase 7 (M1): Sports Mole's personal-use terms led to the private site. |

### In-app agents (running it)

All three run on **Groq's free plan, `openai/gpt-oss-120b`** with low reasoning effort. When its daily
quota runs low they fall back to `openai/gpt-oss-20b` (Groq gives each model its own 200,000-token daily
limit). The provider is set in `.env`. Every call goes through [agents/llm.py](src/oddsmaker/agents/llm.py),
which validates the JSON reply with pydantic, sends problems back for a retry, and logs tokens to `llm_usage`.
**Agents return JSON only and never write to the database**: deterministic code validates the reply and
writes it. LLM output is never used for past matches, so the backtest has none.

| Agent | When | Input | Output | Guardrails |
|---|---|---|---|---|
| **Team news** ([team_news.py](src/oddsmaker/agents/team_news.py)) | daily, kickoffs in the next 36 h | Only the "Team News" section of the match's Sports Mole preview. FPL and ESPN feeds are converted by code and never sent to the LLM. | One record per player: team, status (out / doubtful / available), short reason, expected return, importance (key / rotation / fringe), source URL, a short quote | **Quote check**: a record is shown only if its quote matches the section text (≥ 90% after normalising) and names the player; the quote itself is never stored. **Squad check**: the player must be in that team's current squad (FPL or ESPN rosters), otherwise the record is sent back. **Low-confidence records are hidden**: unverified records are stored with `applied = false` and never shown as fact. A record may still trigger a news hold, and **holds only remove bets**: they never create a pick or change a price. |
| **Data QA** ([data_qa.py](src/oddsmaker/agents/data_qa.py)) | daily, only when `validate --strict` FAILs with a new signature | The failed checks with their offending rows, plus the league's teams and aliases for unmapped names | An explanation per failed check and an alias proposal per unmapped team name, written to `reports/qa/<date>.md` | Only names and checks it was given; team ids must exist in that league. An alias is applied only at ≥ 0.95 confidence *and* after deterministic checks; everything else waits for a human. |
| **Review** ([review.py](src/oddsmaker/agents/review.py)) | weekly (Tuesday) | Figures computed by code: picks, ROI, CLV, holds, biggest misses, current value bets | A short summary plus one sentence per value bet (`reports/weekly/<date>.md`, `pick_explanations` for the site) | **Number check**: every number in its text must appear in its input, and each sentence must quote the bet's book price, fair price and edge. If no bet was made, it must say so. Violations are retried, and if it fails the report is written without its text. |

**Groq vs Ollama** (same 9 EPL previews, 2026-11-28, [reports/live_2026-11-28.md](reports/live_2026-11-28.md)):

| | qwen2.5:7b (Ollama, local) | gpt-oss-120b (Groq) |
|---|---|---|
| quotes verified | 42/71 (59%) | 72/83 (87%) |
| status agrees with FPL | 50/61 (82%) | 61/66 (92%) |
| wrong-team records (before the squad check) | 3 | 0 |
| minutes per match | 2.9 | 0.9 |

Groq also runs on a GitHub runner, while a local model would need a machine that is always on. So
production uses Groq and Ollama is for local tests. Quote verification depends on the text: a later
low-effort run on newer previews verified 53/83.

**Why the LLMs only read text.** Injury news exists only as prose, and turning prose into structured
records is what language models are good at. Probabilities, odds, EV and stakes need to be exact,
reproducible and testable without look-ahead. An LLM's numbers are none of those, and they can't be
backtested. So every number comes from deterministic Python (`pricing/`, `models/`), and the LLMs only add
facts. Even those facts can only *remove* a bet through a hold. With w = 0 they can't move a price.

## Evaluation

### Backtest: models vs the closing line

Walk-forward over 11,234 matches (2020-08-21 to 2026-11-08, five leagues). Every model is refit before
each round on earlier matches only. Lower is better. Source: [reports/backtest.md](reports/backtest.md),
generated and leakage-audited 2026-11-16.

| Model | RPS | Log loss | Brier | RPS gap to closing line (95% CI) |
|---|---|---|---|---|
| Dixon-Coles (goals) | 0.2020 | 0.9936 | 0.5910 | +0.0069 (+0.0059 to +0.0080) |
| Dixon-Coles (shots) | 0.2034 | 0.9959 | 0.5939 | +0.0083 (+0.0072 to +0.0095) |
| Elo | 0.2011 | 0.9887 | 0.5892 | +0.0061 (+0.0051 to +0.0071) |
| Closing line (devigged, multiplicative) | 0.1950 | 0.9689 | 0.5758 | – |

The closing line is Pinnacle where available, and the market average after January 2026. On the 9,866
Pinnacle-only matches, Elo's gap is +0.0062 (+0.0051 to +0.0073). The shots model stands in for the xG
model while Understat is down.

### Pricing: the blend and the frozen bet rule

Source: [reports/pricing.md](reports/pricing.md), generated 2026-11-16. Everything was fit on 2020/21–2023/24
and tested on 2024/25 onward (4,004 matches).

- **w fit:** training RPS is 0.19561 at w = 0, 0.19570 at 0.05, 0.19607 at 0.2 and 0.20088 at w = 1. Any
  weight on the model makes it worse, so w = 0. MIN_EV stays at the 3% default: no threshold beat it
  clearly in a bootstrap.
- **Test-period results**, bets at football-data.co.uk pre-close prices, flat stakes:

  | Where the bet is placed | Bets | ROI (95% CI) | CLV vs fair close, Shin (95% CI) |
  |---|---|---|---|
  | Best price across all books tracked | 386 | −16.7% (−32.8% to +1.3%) | +3.7% (+2.4% to +5.0%) |
  | Bet365 only | 24 | −32.4% (−87.1% to +34.7%) | −6.9% (−12.6% to −1.6%) |

- **Why that +3.7% CLV isn't a real edge.** The rule picks the most out-of-line price on the board, and
  some of those are stale or mistaken prices that couldn't really be bet. The best price is taken over far
  more books than our seven. And longshots still lost: above a price of 5.00 the bets were expected to win
  about 17 times and won 8. The one real book (Bet365) shows negative CLV. ROI can't be told apart from zero
  either way.
- The test seasons are not fully clean: Shin devig and the MIN_EV selection rule were chosen after seeing
  them. That's why the rules were **frozen on 2026-11-16**, and live matches since then are the true
  out-of-sample test. Two later rule exceptions (the 2-hour sharp-price age limit and news holds) were
  decided on principle before any live pick existed ([reports/pricing_notes.md](reports/pricing_notes.md)).

### Live since the 2026-11-16 freeze

Measured 2026-11-28 21:36 UTC ([reports/live_2026-11-28.md](reports/live_2026-11-28.md)). The live system
started pricing on 2026-11-19.

- **Picks: 0. News holds: 0. Settled results, ROI and CLV: none.** Not one value bet has qualified yet.
  With w = 0 a pick needed (under rules v1) one of seven US books to be at least 3% above a devigged sharp price taken
  within 2 hours of it. That is expected to be rare, but 0 so far is a fact, not yet evidence.
- 314 predictions for 107 matches. 13 of those matches had a result at query time (last pre-kickoff
  price from Kalshi): RPS 0.2495, log loss 1.1505, Brier 0.6963. With n = 13 that says nothing yet.
- 57 more predicted matches had kicked off but had no result: they fell outside the fixtures job's
  refresh window before the first successful production run. The data-validator caught this, and the
  window now reaches back up to 14 days, so the next daily run fills them.
- The site's **Track record** page recomputes these from the live database.

### Running costs (all free tiers)

| Resource | Free limit | Used / expected |
|---|---|---|
| The Odds API | 500 credits/month (our budget 400) | 16 used in November 2026 (10 odds pulls, 5 one-off team-mapping calls, 1 Pinnacle check), 484 remaining (header at 2026-11-28 15:37 UTC). Expected ~120–195/month ([docs/schedule.md](docs/schedule.md) estimate) |
| Groq | 200,000 tokens/day per model | First production daily run (29 matches, a busiest-day size): 89,593 tokens. All Groq use to date: 195,562 tokens. Cost $0 |
| GitHub Actions | free for public repositories | The repo is public, so 0 billed minutes. Runs so far: daily 21.2 min (29 matches), early-odds 2.2 min, gate-only tick 0.3 min. Estimate if the repo were private: ~1,500 of 2,000 min/month ([docs/schedule.md](docs/schedule.md)) |
| Supabase | 500 MB database, 5 GB egress | 43 MB (16,767 matches, 127,984 odds snapshots) |
| Streamlit Community Cloud | free, sleeps when idle | one private app |

Two free-tier conditions to keep in mind: GitHub disables scheduled workflows in a public repository
after 60 days without activity (the weekly report commit counts), and Supabase pauses a free project after
a week without activity (the scheduled jobs keep it awake).

## Limitations

- **No xG model.** Understat has been down since 2026-11-13. The shots-based stand-in is the weakest model
  (RPS 0.2034).
- **Thin injury data outside the EPL.** FPL covers only the Premier League. The ESPN injuries feed has
  returned empty lists every time we checked, so La Liga, Bundesliga, Serie A and Ligue 1 depend on one
  source, Sports Mole read by an LLM. Shown records since 2026-11-20 (linked to a match): EPL 359,
  Ligue 1 35, Serie A 26, Bundesliga 21, La Liga 16.
- **Efficient markets.** Closing lines are hard to beat with public data. Our models are about 3% worse
  in RPS, so the market sets our prices (w = 0) and value bets are rare and small.
- **Small samples.** 0 live picks so far. The backtest's 386 best-price bets give an ROI interval
  30 points wide. Bootstrap intervals are slightly too narrow because matches in a round are correlated.
- **Free-tier limits.** 400 Odds API credits allow about one opening pull per league per round, plus one
  pull per kickoff window, so there is no line tracking in between. Groq's 8,000 tokens/min makes the daily
  team-news run take up to ~20 minutes. GitHub delays or drops scheduled runs under load: only 1 of
  roughly 10 due ticks ran on 2026-11-28. A window that is missed entirely has no closing line.
- **Pinnacle history ends in January 2026**, so later backtest matches use a weaker benchmark
  (market average).
- **The site sleeps when idle.** Streamlit's free plan wakes it on the next visit (about 30 s).
- **The site is private** because of Sports Mole's personal-use terms, and because ESPN, The Odds API and
  Kalshi were never checked for public display (see the top of this page).

## Repository layout

```
src/oddsmaker/   config, db, teams, ingest/, features/, models/, pricing/, agents/, backtest/, jobs/
app/             Streamlit site (read-only)        config/   bookmakers, news sources, pricing (frozen)
reports/         backtest, pricing, live snapshot  docs/     sources & terms, schedule, site, TODO
tests/           pytest suite                      .github/  scheduled workflows
```

Project rules for contributors (and for Claude Code) are in [CLAUDE.md](CLAUDE.md). Open items are in
[docs/TODO.md](docs/TODO.md).
