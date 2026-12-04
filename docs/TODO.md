# TODO

Deferred items. Check this file at the start of every phase.

## Standing rule: pricing rules frozen on 2026-11-16
- **Do not change any pricing rule because of 2024/25+ results** (user decision, 2026-11-16). Frozen: Shin
  devig, sharp-price order, blend formula and how w is fit, the bet rule and 0.08 gap, quarter-Kelly with
  the 2% cap, the MIN_EV selection rule, and the values in `config/pricing.yaml` (w = 0, MIN_EV = 3%).
- Still allowed: refitting w / MIN_EV with the same procedure on 2020/21-2023/24 only (e.g. for the xG
  model), result-independent bug fixes, new report tables.
- Live results on matches after 2026-11-16 are the true out-of-sample test. Keep them separate from the
  backtest in every report. Details: "Rules frozen" in `reports/pricing_notes.md`. Ask the user before
  any exception and record it there.
- **Rules v2 (user decision 2026-12-04):** MIN_EV 1%, frozen 2026-12-04; everything else as v1. v1 (3%) stays
  frozen history from 2026-11-16: its picks keep their own Track record section and are never re-scored.
  Picks store `rules_version`. 1% backtest: `reports/pricing_v2_1pct.md` (next to the 3% `reports/pricing.md`).

## Done in Phase 1
- [x] **Enforce append-only history.** `src/oddsmaker/db/append_only.py` has insert-only helpers plus a global
  ORM guard that blocks UPDATE/DELETE on `odds_snapshots` / `predictions`. Tests: `tests/test_append_only.py`.
- [x] **pre_close taken_at.** Now kickoff − 1 min, a guaranteed upper bound on fdcouk's collection time.
  `data/odds.db` was rebuilt once (with user approval) to apply it.
- [x] **Overround bounds.** The user approved the per-book bounds and the WARN rule (Pinnacle stays strict at
  1.01–1.06). `.claude/agents/data-validator.md` now matches `jobs/validate.py`.
- [x] **Terms recorded** in `docs/sources.md` (football-data.co.uk read; Understat unreadable, site down).

## Done in Phase 2
- [x] **Shots model.** `models/dixon_coles.py` `fit_shots` (as-of shot-to-goal rates, bad SOT rows clipped,
  the match without shots dropped from its training).
- [x] **Closing-line benchmark fallback** and **bad-snapshot filter**: `backtest/benchmark.py` (Pinnacle
  closing, then market-average closing; `OVERROUND_BOUNDS` applied before devigging).
- [x] fdcouk `pre_close` timestamps are not used anywhere in Phase 2 (no line-movement analysis).
- [x] **matplotlib** approved by the user (2026-11-16) and added to `pyproject.toml` and the CLAUDE.md stack.
- [x] **Flaky `test_throttle_spacing`** fixed: `Throttle.wait` loops until the full interval has elapsed.

## Carried over (first due in Phase 2)
- [ ] **Understat xG backfill is blocked.** understat.com showed a maintenance page on 2026-11-13 and the
  user reported it still down on 2026-11-16. Retry `python -m oddsmaker.ingest.understat` at most once a
  day. When it works: first read its robots.txt and terms and update `docs/sources.md`, then add the
  printed Understat names to `config/teams.yaml` (key `understat:`; don't guess), re-run, and validate.
  The user decided not to add another xG source for now.
- [ ] **xG Dixon-Coles version.** Add it only once Understat data exists: feed match_xg through
  `dixon_coles.fit_from_expected_goals` (same path as the shots model), add it to `walk_forward.MODELS`,
  rerun the backtest and the leakage-auditor.
- [ ] Reminder for later phases: fdcouk `pre_close` timestamps (kickoff − 1 min) are upper bounds, not real
  times: don't use them for line-movement analysis. 2017/18–2018/19 kickoffs are 00:00 UTC on the match date.

## Done in Phase 3
- [x] **w and MIN_EV fit on earlier seasons only** (2020/21-2023/24, evaluated on 2024/25 onward) from
  `data/backtest/predictions.csv`: `backtest/pricing_backtest.py`, results in `reports/pricing.md`, fitted
  values in `config/pricing.yaml` (read them with `pricing.params.load_pricing_params`). Model
  hyperparameters were left at their untuned defaults.
- [x] **Shin devig** added (`pricing/devig.py`) and compared with multiplicative on the sharp pre-close
  price and the closing benchmark (table in `reports/pricing.md`).

- [x] **Shin is the default devig** (user decision, 2026-11-16): CLAUDE.md, `pricing.devig.DEFAULT_DEVIG`,
  `pricing_backtest --devig` default. CLV uses the closing line devigged the same way.

## Open after Phase 3
- [ ] **The model has no weight (w = 0).** Refit w (rerun `pricing_backtest`) whenever p_model changes, first
  of all when the xG Dixon-Coles version exists. Until w > 0 the "check news" flag cannot fire.
- [x] **Phase 5:** w / MIN_EV come from `config/pricing.yaml`. User decision 2026-11-19: pricing.yaml wins;
  `price_upcoming` warns and ignores a different `.env` MIN_EV.
- [x] **Live p_sharp fallback is the Kalshi midpoint** (done in Phase 4: `jobs/price_upcoming.sharp_order`).
  Pinnacle is still on The Odds API (checked 2026-11-19), so Kalshi is only the fallback. The backtest used the
  Betfair Exchange and then the market average instead, because there is no Kalshi history.
- [ ] **Phase 2 benchmark still uses multiplicative devig** (`backtest/benchmark.py`,
  `reports/backtest.md`). Optional: switch it to `DEFAULT_DEVIG` and regenerate the Phase 2 report
  (then rerun the leakage-auditor).
- [ ] **Best-price results are an upper bound.** football-data.co.uk's `Max*` covers far more books than our
  seven Indiana books. Phase 4 now collects their real snapshots (first pull 2026-11-19); once a few weeks of
  matches have settled, measure ROI/CLV on our own books' prices (needs the Phase 6 settle job).

## Done in Phase 4
- [x] Schema (user-approved 2026-11-19): `odds_snapshots.spread_home/draw/away` (added in place by
  `db/schema.add_missing_columns`) and an append-only `lineups` table.
- [x] Live jobs with `--dry-run`: `ingest/fixtures.py`, `odds_api.py`, `kalshi.py`, `lineups.py`,
  `fpl_injuries.py`, `jobs/price_upcoming.py`. Team aliases for fdorg, espn, odds_api, kalshi, fpl.
- [x] Validator: check 3 scans the live API caches; check 8b checks the live schedule windows.

## Open after Phase 4
- [ ] **No closing line is labelled yet.** Live snapshots are stored as `opening` then `pre_close`; the closing
  line is the last `pre_close` before kickoff. The Phase 6 settle job should read it that way to fill
  `picks.closing_price` / `clv` / `result` (picks are not append-only).
- [ ] **93 duplicate Kalshi rows**: `opening` at 2026-11-19 17:02:35.7 UTC and identical `pre_close` rows
  3.4 s later (a re-run that read the 5-minute cache). They predate the fix that stamps rows with the fetch
  time and stores changes only. Same prices, so harmless; they stay (append-only). Note `pre_close` only means
  "not the first snapshot", not "near kickoff": closing-line code must pick the last snapshot before kickoff
  by time.
- [ ] **Matches beyond the 5-day odds pull are priced on Kalshi alone** (no Indiana prices yet, so no picks).
  Expected; they move to Pinnacle once the opening pull reaches them.
- [x] **Lineups / injuries as inputs.** Phase 5 (user's instructions, 2026-11-19) replaced the planned
  capped xG adjustment with the news-hold rule (w = 0, so the model would not move prices anyway).
  Lineups and injuries trigger holds; they are still not model inputs.
- [ ] **Results for live matches:** `ingest.fixtures` fills scores from football-data.org (COALESCE, never
  clears), and football-data.co.uk remains the source of shots. Make the daily results refresh part of the
  Phase 6 schedule so the models train on last weekend's games.
- [x] **Sharp-price staleness** (decided 2026-11-19, exception 1 in `reports/pricing_notes.md`): value-bet
  decisions need a sharp price within 2 h of the book price (Pinnacle, else Kalshi with spreads <= 6c, else
  no pick); display uses the latest price and stores `predictions.sharp_source` / `sharp_taken_at`.
- [x] **Deciding sharp price stored on each pick** (user decision 2026-11-19): `picks.sharp_source`,
  `sharp_taken_at`, `p_sharp`. EV and stake are recomputable from the DB (pick p_sharp + prediction p_model +
  the `:w=` in model_version); test `test_picks_can_be_recomputed_from_the_database_alone`.
- [x] **Phase 7 site: show "as of"**: match cards show the prediction's sharp source and age; value bets show
  the age of the pick's deciding sharp price.
- [ ] **CLV must use snapshots taken after the pick** (the last pre_close before kickoff, and after the
  prediction's created_at), or a pick made after the final pull gets zero CLV by construction.
- [x] **MIN_EV source:** decided in Phase 5 (see above).

## Done in Phase 5
- [x] Schema (user-approved 2026-11-19): `injuries.expected_return`, `injuries.source`, table `news_holds`.
- [x] Agents: `agents/llm.py` (anthropic | ollama, pydantic JSON, retries with feedback, token/cost log in
  `data/llm_usage.jsonl`), `team_news.py`, `data_qa.py` (`validate --qa`), `review.py`.
- [x] News-hold rule (exception 2 in `reports/pricing_notes.md`), wired into `price_upcoming`.

## Open after Phase 5
- [x] **Team-news sources approved (2026-11-27):** Sports Mole previews (index
  `https://www.sportsmole.co.uk/football/preview/`, one preview per match) and the ESPN injuries JSON.
  Conditions: store only extracted facts and the page URL, never article text (reason <= 80 chars,
  expected_return <= 40; page cache purged after 2 days); credit each source with a link on the site.
- [x] **LLM provider:** the owner chose Ollama (local, free), 2026-11-27. `OLLAMA_NUM_CTX` (default 16384)
  is sent with every call so long prompts are not silently cut.
- [x] **First real team-news run (2026-11-28, Ollama qwen2.5:7b, EPL)** found: recall 54 of ~81 FPL absences,
  confidence always 1.0, "expected back" labelled doubtful, about 6 min per match. Fixed the same day (owner's plan):
  - FPL is converted by code in `ingest/fpl_injuries.py` (0% chance or a return date after kickoff = out;
    importance from the share of league starts); the LLM never sees FPL data, so every FPL absence is covered.
  - ESPN injuries JSON is converted by code (`source = 'espn'`).
  - The LLM reads only the Sports Mole "Team News" section (up to "We say:").
  - Self-reported confidence replaced by an evidence check: each record carries a short quote; `applied` only if
    the quote is in the section and names the player (confidence stored as 1.0 / 0.0; quote never stored).
  - `ingest/fpl_injuries.DEPARTED` now also skips "has departed" and "has returned to <club>".
- [x] **Old team-news rows:** the 54 first-run records (LLM over FPL data) set to `applied` = 0 on 2026-11-28
  (owner decision; the code-converted FPL rows replace them). Backup:
  `data/backups/odds-before-first-run-hide-2026-11-28.db`.
- [ ] **Rerun after the fixes (2026-11-28, qwen2.5:7b, EPL, 9 matches)**: FPL by code covers 85 of 85 FPL
  absences. Sports Mole (LLM, section only): 71 records, 42 with a verified quote (>= 90% similar after
  normalisation). On the 61 absences FPL also lists, status agrees on 50 (82%); 32 of 38 (84%) for verified
  records, 18 of 23 (78%) for unverified ones. 2.9 min per match (26 min wall for 9), no retries. Open:
  - [x] **Wrong-team records:** fixed 2026-11-28 with a squad check (`ingest/squads.py`): a record counts only
    if the player is in that team's current squad (FPL for the EPL, ESPN rosters for the other leagues; all 80
    teams in the window had a squad). It catches exactly the three Everton/Liverpool records.
  - **"Doubtful" vs FPL "out"** on 8 records, mostly FPL "Unknown return date (0%)". May be a real source
    difference (Sports Mole calls them doubts); FPL rows are the structured truth for the EPL.
  - **Only 59% of quotes verify** even with fuzzy matching; qwen2.5:7b paraphrases. A larger local model or a
    hosted one would likely verify more.
  - Single-name players ("Joelinton", "Savio") don't match FPL's full names on purpose (a lone name like
    "Gabriel" is ambiguous); they show as "absence not in FPL" in comparisons.
- [x] **Phase 6, Groq daily budget on CI (free-tier-guard F2):** done in Phase 6 (llm_usage table). `GroqProvider.tokens_today()` reads
  `data/llm_usage.jsonl`, which is empty on a fresh GitHub runner, so the 200,000 tokens/day guard would see 0.
  Persist the usage log (DB table, committed file or Actions cache) or cap matches per run before scheduling.
  (F1, an uncapped 429 wait, was fixed: a retry-after over 120 s now fails the call.)
- [x] Squad check edge case (free-tier-guard F4): Phase 6 refetches the squad once (bypassing the cache)
  before a record is dropped (`Squads.refresh`, `MatchBundle.refreshed_squad`).
- [x] Low priority (done in Phase 6): `jobs/validate.py` check 3 did not scan the ESPN `/teams` names `ingest/squads.py` resolves
  (an unmapped club only skips that team's squad check, with a log warning). Add the `espn_rosters` cache to it.
- [x] **Provider choice for Phase 6:** Groq `openai/gpt-oss-120b` in production (owner, 2026-11-27),
  Ollama for local tests. Groq added as a third provider (free plan, `openai/gpt-oss-120b`), with
  client-side limits (8,000 tokens/min, 30 requests/min, 200,000 tokens/day; 429 + retry-after handled). Same 9
  EPL matches, 2026-11-28:

  | | qwen2.5:7b (Ollama) | gpt-oss-120b (Groq) |
  |---|---|---|
  | quotes verified | 42/71 (59%) | 72/83 (87%) |
  | status agrees with FPL | 50/61 (82%) | 61/66 (92%) |
  | wrong-team records (before the squad check) | 3 | 0 |
  | minutes per match | 2.9 | 0.9 (incl. waits for the per-minute limit) |

  Groq used about 43,500 tokens for 9 matches (11 calls; 2 retried after hitting the 4,096-token output cap),
  so a 40-match weekend is about 190,000 tokens: close to the 200,000/day cap if run in one day. Spread the
  pulls (previews appear 1-2 days before kickoff) or cap matches per run. GitHub Actions can call Groq (no
  local model needed); `GROQ_API_KEY` would go into the repo's Actions secrets.
- [x] **Phase 6 schedule:** done (`docs/schedule.md`). Owner's change: team news runs once a day for the next
  36 h (not in the tick); the tick's news holds read the stored records. `validate --strict` (QA on FAIL)
  daily, `review` weekly. Re-extraction only when a preview's section changes (hash in `job_state`).
- [x] **Phase 7 site: credit sources** (done: each injury links FPL / ESPN / the Sports Mole preview). Wherever a team-news fact appears, link its source: `credit_name` /
  `credit_url` from `config/news_sources.yaml` (Sports Mole, ESPN), FPL for FPL rows. Never show article text.
- [ ] **ESPN injuries schema unverified:** the endpoint returned empty lists on 2026-11-19 and 2026-11-27. The
  parser follows ESPN's other-sport injuries feeds; check it against the first non-empty response.
- [x] **Phase 7 site** (done; explanations stored in `pick_explanations`, user decision 2026-11-28): current value bets = latest prediction's picks minus those held
  (`pricing.news_hold.current_bets`); show `news_holds` with the injury/lineup behind each; show injuries only
  where `applied` is true. Per-pick explanations are in `reports/weekly/<date>.md` (not in the DB yet; decide
  whether the site needs them stored).
- [x] **Legacy FPL rows:** the 95 pre-Phase-5 FPL rows were backfilled to `applied = 1` (owner decision
  2026-11-27: they come straight from the official FPL API, not the LLM). `source` stays NULL on them (readers
  treat NULL + the FPL URL as FPL). Backup: `data/backups/odds-before-applied-backfill-2026-11-27.db`.
- [x] **free-tier-guard F4:** `ODDS_API_KEY` / `FOOTBALL_DATA_ORG_KEY` are `SecretStr` (Phase 6).
- [x] **GitHub Actions minutes (free-tier-guard W1):** estimated in `docs/schedule.md`.
- [x] `reports/qa/last_failures.json`: the signature is in `job_state` when run from validate (Phase 6).

## Done in Phase 6 (automation / Supabase, 2026-11-27)
- [x] **Cron for the live jobs:** five workflows (`.github/workflows/`), one runner (`jobs/run.py`), cheap
  gates (`jobs/gate.py`). Credits, Groq tokens and Actions minutes per job in `docs/schedule.md`.
- [x] **football-data.org terms** read (2026-11-27, `docs/sources.md`): the site must show "Football data
  provided by the Football-Data.org API" (Phase 7).
- [x] **Odds API usage log persisted:** `odds_api_usage` table (user-approved schema, 2026-11-27).
- [x] **GitHub Actions minutes:** estimate and options in `docs/schedule.md`.
- [x] **Kalshi rate limit** recorded in `docs/sources.md` (no number published for unauthenticated calls).
- [x] **football-data.co.uk is in no scheduled job** (owner decision 2026-11-27, its terms); history
  refreshes stay manual (`python -m oddsmaker.ingest.football_data_uk`). No email needed.
- [x] **Paths outside a checkout:** `DATABASE_URL` in production; `ODDSMAKER_DATA_DIR` overrides `data/`.
  Fixed 2026-11-28 after the first daily run failed (`pip install .` put the package in site-packages, so
  `REPO_ROOT` pointed at `lib/python3.12` and `config/teams.yaml` was not found): `config.find_project_root`
  uses `ODDSMAKER_HOME`, else the source checkout, else the working directory or its nearest parent holding
  `pyproject.toml` + `config/teams.yaml`. The workflows also install editable and set `ODDSMAKER_HOME`.
  Test: `test_config_paths_resolve_when_installed_into_site_packages` (fails on the old code).
- [x] **Postgres check of `jobs/validate.py`:** check 2 subquery alias, check 4b overround in Python (no
  `ROUND(double, int)` in Postgres), check 5 UTC date via `AT TIME ZONE 'UTC'`, check 7 checks the column is
  timestamptz on Postgres, check 8b binds datetimes (not text) on Postgres. Not yet run against Supabase:
  see "Open after Phase 6".
- [x] Results for live matches: the daily job's fixtures step (yesterday through +10 days) and the
  morning-after job fill scores; models refit on every pricing run.
- [x] **Settle job** (`jobs/settle.py`): result, CLV against the last sharp snapshot before kickoff and after the
  prediction (Shin, Pinnacle then Kalshi), closing_price from the same book. Idempotent.
- [x] Check 6 (xG) is a WARN while no Understat rows exist, so the daily `--strict` run doesn't fail every day.

## Open after Phase 6
- [x] **Copied to Supabase (2026-11-28):** all 13 tables, row counts equal (127,555 odds snapshots, 16,767
  matches), sequences reset. `validate` on Postgres gives the same result as on SQLite for every check, and the
  three gates and a `job_state` write work there.
- [x] **CLV coverage** (shown on the Track record page as "CLV over n of N picks"): picks made at the last pre-kickoff tick have no later snapshot, so their CLV stays NULL by
  design (the rule above). Only picks made earlier (opening pull, earlier ticks) get CLV. Report CLV coverage
  with the CLV figures (Phase 7 track record).
- [x] **Groq low effort** measured 2026-11-28 on the same 9 EPL previews: low 2,624 tokens/match, 53/83 quotes
  verified; medium 4,311 tokens/match, 53/86. Production uses low (`docs/schedule.md`).
- [ ] Re-check quote verification rates after the first few weeks of production runs.
- [x] **Actions minutes, first week:** moot since the repository went public (0 billed minutes on standard
  runners; checked 2026-11-28). Measured: daily 21.2 min (29 matches), early-odds 2.2, gate-only tick 0.3.
- [ ] **Scheduled runs can be late or dropped** under GitHub load. The tick decides on its scheduled slot and
  catches up a dropped window 20-45 min before kickoff; a window missed entirely has no closing line.
- [x] **Phase 7 site: read injuries by team, as of kickoff, not by `match_id`** (done, `webdata.injuries_as_of`). Team-news / ESPN rows are a
  per-team change log (a row only when status, importance or verification changes, Phase 5 design), so an
  absence that started before one fixture has no row with the next fixture's `match_id`. News holds already
  read them by team and time (`pricing/news_hold.news_events`). (data-validator, Phase 6.)
- [ ] **`applied` flips between team-news runs** (47 groups locally): the same status re-stored because the
  quote verified in one run and not in the next. Each flip is a real change in evidence; the digest dedupe now
  limits re-reads to changed previews. Revisit if it shows on the site.
- [ ] Low priority: cache 404s for a day (`ingest/http.py`); pin dependency versions or add a lock file.
- [ ] Optional: a CI workflow running `pytest` / `ruff` on push (costs Actions minutes on a private repo).

## Done in Phase 7 (website, 2026-11-28)
- [x] **Site stays private** (owner decision 2026-11-28): invite-only Streamlit app, so Sports Mole facts stay
  personal and non-commercial (free-tier-guard M1). Recorded in `docs/sources.md`. The Supabase Data API was
  disabled at project creation (owner); `docs/site.md` step 1 keeps the check queries (guard H1).
- [x] Streamlit site in `app/` (four pages, footer with the football-data.org attribution), reads only the
  database through a read-only role, 5-minute cache, no external calls. Setup and deploy: `docs/site.md`.
- [x] Schema (user-approved 2026-11-28): append-only `pick_explanations(pick_id, sentence, model, created_at)`,
  written by the weekly review after its number check.
- [x] `players.py` holds `normalize_name` / `same_player` (re-exported by `pricing.news_hold`) so the site does
  not import the model stack.

## Open after Phase 7
- [ ] **Owner steps:** create the `site_reader` role, test with `python app/check_readonly.py`, deploy on
  Streamlit Community Cloud (`docs/site.md` steps 1-4), and set the app to private, invite-only
  (owner decision 2026-11-28: professor and TA only; `docs/sources.md` "Website display").
- [ ] `pick_explanations` is created on Supabase by the first weekly review run (or `oddsmaker-init-db`); until
  then the site shows "No explanation yet". The default privileges in `docs/site.md` give site_reader access.
- [ ] Team-news / ESPN injury rows older than 10 days before kickoff are hidden (no "back fit" rows from those
  sources), so a long absence listed unchanged in Sports Mole can disappear from the site. FPL covers the EPL.
- [ ] Matches page renders every card (83 matches: about 2.5 s server time locally). If it feels slow on
  Streamlit Cloud, render details only for an opened match.

## Phase 8 (submission, 2026-11-28)
- [x] `README.md`: overview, architecture diagram, setup, data sources and terms, AI section, evaluation,
  limitations. Live numbers from `reports/live_2026-11-28.md` (read-only queries on Supabase that day).
- [x] Clean-up: `ruff check` and `pytest` pass (209 tests); the empty-folder `.gitkeep` files removed;
  `pyproject.toml` readme points to `README.md`; `.env.example` defaults to Groq (production) instead of
  the paid Anthropic API. Secret scan of the working tree and all git history: nothing found.
- [ ] **Only 1 of ~10 scheduled ticks ran on 2026-11-28** (17:28 UTC; due every 30 min from 15:30). Watch the
  Actions tab over the next round; if ticks keep dropping, kickoff windows will lose their closing line
  (see "Scheduled runs can be late or dropped" above).
- [ ] **No live pick, hold or lineup yet** (2026-11-28). Re-run the live snapshot queries and add a dated
  `reports/live_<date>.md` once picks have settled; update the README's live section from it.
- [x] Weekly review no longer puts player names or hold details in `reports/weekly/` (committed to the public
  repo; Sports Mole facts stay on the private site). Code default `LLM_PROVIDER` is now groq, not the paid
  Anthropic API (free-tier-guard, Phase 8).
- [x] **Results catch-up** (data-validator, Phase 8): 48 matches of 2026-11-20 to 22 stayed `scheduled` because
  fixtures refreshed only yesterday..+10 days. `ingest/fixtures.oldest_unfinished` now widens the window back to
  the oldest unfinished match (max 14 days; ESPN cross-check stays on the usual window). Check after the next
  daily run that check 8b is clean and the Track record page counts those matches.
- [x] **Groq data terms** read and recorded 2026-11-28 (`docs/sources.md`, "Groq"): no training on inputs or
  outputs, nothing kept by default, abuse/reliability logs up to 30 days, ZDR available, and no free-plan
  difference found. Owner actions still open: turn on ZDR in the Groq Console if eligible, and decide whether
  sending the Sports Mole team-news section to Groq fits Sports Mole's personal-use terms.
- [x] **Component model columns (user-approved 2026-11-28):** nullable `predictions.p_elo_h/d/a`,
  `p_dc_h/d/a`, written by `price_upcoming` for the site's "Why this price"; display only (p_model,
  p_final, picks and the skip rule unchanged; w = 0, freeze applies). Added on Supabase the same day
  (one transaction, lock_timeout 5 s, 314 rows kept, all NULL); `site_reader` can select them. Older
  predictions keep only p_model; a match gets the values on its next new prediction.
- [ ] FPL and Kalshi terms were never read (only robots/rate limits). Read them before any public display.
- [ ] Not done in Phase 8 (still open above): Understat/xG model, ESPN injuries schema, quote-verification
  re-check, dependency pinning, 404 caching, optional CI workflow.
