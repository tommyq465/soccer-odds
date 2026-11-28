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
- [ ] **Phase 7 site: show "as of"** from `predictions.sharp_taken_at` next to the fair odds.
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
- [ ] **Phase 6, Groq daily budget on CI (free-tier-guard F2):** `GroqProvider.tokens_today()` reads
  `data/llm_usage.jsonl`, which is empty on a fresh GitHub runner, so the 200,000 tokens/day guard would see 0.
  Persist the usage log (DB table, committed file or Actions cache) or cap matches per run before scheduling.
  (F1, an uncapped 429 wait, was fixed: a retry-after over 120 s now fails the call.)
- [ ] Squad check edge case (free-tier-guard F4): a roster cached up to 1 day may miss a brand-new signing and
  drop his record. Consider a soft flag instead of a rejection when the roster is old or small.
- [ ] Low priority: `jobs/validate.py` check 3 does not scan the ESPN `/teams` names `ingest/squads.py` resolves
  (an unmapped club only skips that team's squad check, with a log warning). Add the `espn_rosters` cache to it.
- [ ] **Provider choice for Phase 6.** Groq added as a third provider (free plan, `openai/gpt-oss-120b`), with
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
- [ ] **Phase 6 schedule:** `team_news` after `fpl_injuries` and `lineups`, before `price_upcoming`;
  `validate --strict --qa` daily; `review` weekly. Re-extraction happens only when a match's evidence changes.
- [ ] **Phase 7 site: credit sources.** Wherever a team-news fact appears, link its source: `credit_name` /
  `credit_url` from `config/news_sources.yaml` (Sports Mole, ESPN), FPL for FPL rows. Never show article text.
- [ ] **ESPN injuries schema unverified:** the endpoint returned empty lists on 2026-11-19 and 2026-11-27. The
  parser follows ESPN's other-sport injuries feeds; check it against the first non-empty response.
- [ ] **Phase 7 site:** current value bets = latest prediction's picks minus those held
  (`pricing.news_hold.current_bets`); show `news_holds` with the injury/lineup behind each; show injuries only
  where `applied` is true. Per-pick explanations are in `reports/weekly/<date>.md` (not in the DB yet; decide
  whether the site needs them stored).
- [x] **Legacy FPL rows:** the 95 pre-Phase-5 FPL rows were backfilled to `applied = 1` (owner decision
  2026-11-27: they come straight from the official FPL API, not the LLM). `source` stays NULL on them (readers
  treat NULL + the FPL URL as FPL). Backup: `data/backups/odds-before-applied-backfill-2026-11-27.db`.
- [ ] **free-tier-guard F4 (pre-existing):** `ODDS_API_KEY` / `FOOTBALL_DATA_ORG_KEY` are plain `str` in
  `Settings`, so `repr(get_settings())` would show them; make them `SecretStr` like the Anthropic key.
- [ ] **GitHub Actions minutes (free-tier-guard W1):** still applies to the Phase 6 cron.
- [ ] `reports/qa/last_failures.json` is run state; on a GitHub runner, commit it or persist it with the DB.

## Due in Phase 6 (automation / Supabase)
- [ ] **Cron for the live jobs**, e.g. every 30 min: `fixtures` (cached 30 min) -> `odds_api --mode auto` ->
  `kalshi` -> `lineups` -> `fpl_injuries` -> `price_upcoming`. Check the Odds API credit estimate again
  against the real workflow schedule with the free-tier-guard.
- [ ] **football-data.org terms**: read the site terms before the public website shows derived numbers.
- [ ] **Persist the Odds API usage log** (free-tier-guard F3). `data/odds_api_usage.jsonl` is gitignored, so on a
  GitHub runner the pace projection sees no history. The hard cap (`x-requests-used`) and the per-league dedupe
  (which also reads the newest DB snapshot) still hold. Move the log to a DB table or a workflow artifact.
- [ ] **GitHub Actions minutes** (F9). A 30-min cron running every job is ~1,440 runs/month: over the 2,000 free
  minutes of a private repo at >1.4 min/run. Use one consolidated workflow per tick with cached pip, limit the
  odds/lineups tick to match hours (e.g. `*/30 10-23 * * *`), run fixtures/FPL hourly or less. Check whether the
  repo is public (no minute limit on standard runners).
- [ ] **Kalshi rate limit** (F6): record Kalshi's published limit in `docs/sources.md` before scheduling.
- [ ] **Confirm automated fetching with football-data.co.uk** before enabling the daily cron. Their data page
  says use is "intended for private individuals only, NOT commerical or data training products using automated
  bots/scrapers/AI" (see `docs/sources.md`). Consider emailing the owner (`contact.php`).
- [ ] **Make the default DB path work outside a source checkout.** `REPO_ROOT` in `src/oddsmaker/config.py`
  uses `Path(__file__).parents[2]`. For GitHub Actions and Supabase, rely on `DATABASE_URL` or add an override.
- [ ] **Postgres check of `jobs/validate.py`.** Check 7's raw-format test is SQLite-only; verify `DATE()` in
  check 5 on Postgres.
- [ ] Low priority: cache 404s for a day (`ingest/http.py`); pin dependency versions or add a lock file.
