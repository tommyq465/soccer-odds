# TODO

Deferred items. Check this file at the start of every phase.

## Done in Phase 1
- [x] **Enforce append-only history.** `src/oddsmaker/db/append_only.py` has insert-only helpers plus a global
  ORM guard that blocks UPDATE/DELETE on `odds_snapshots` / `predictions`. Tests: `tests/test_append_only.py`.
- [x] **pre_close taken_at.** Now kickoff − 1 min, a guaranteed upper bound on fdcouk's collection time.
  `data/odds.db` was rebuilt once (with user approval) to apply it.
- [x] **Overround bounds.** The user approved the per-book bounds and the WARN rule (Pinnacle stays strict at
  1.01–1.06). `.claude/agents/data-validator.md` now matches `jobs/validate.py`.
- [x] **Terms recorded** in `docs/sources.md` (football-data.co.uk read; Understat unreadable, site down).

## Due in Phase 2 (models and backtest)
- [ ] **Understat xG backfill is blocked.** understat.com showed a maintenance page on 2026-11-13. Retry
  `python -m oddsmaker.ingest.understat` at most once a day. When it works: first read its robots.txt and
  terms and update `docs/sources.md`, then add the printed Understat names to `config/teams.yaml` (key
  `understat:`; don't guess), re-run, and validate. The user decided not to add another xG source for now.
- [ ] **Shots model while xG is missing.** `matches.home_shots/away_shots/home_sot/away_sot` (fdcouk
  HS/AS/HST/AST) are filled for 16,610 of 16,611 matches. Use them for a shots-based model version. These are
  post-match stats: as-of features may only use matches that kicked off before the one being priced. Two
  source rows have SOT > shots (EPL 2021-08-15 Newcastle–West Ham, Serie A 2026-10-29 Fiorentina–Atalanta),
  and Union Berlin–Bochum 2024-12-14 has no shots; `jobs/validate.py` check 9 lists them.
- [ ] **Closing-line benchmark fallback.** Pinnacle closing (`PSC*`) ends 4–14 Jan 2026 and is absent in
  2026/27. Benchmark with devigged Pinnacle closing, falling back to devigged market-average closing
  (`market_avg`, kind `closing`). See `reports/data_report.md`.
- [ ] **Filter bad odds snapshots before devigging.** 68 of 127k fdcouk snapshots are outside
  `OVERROUND_BOUNDS` (`jobs/validate.py`). They stay in the raw history; exclude them in benchmarks and p_sharp.
- [ ] fdcouk `pre_close` timestamps (kickoff − 1 min) are upper bounds, not real times: don't use them for
  line-movement analysis. 2017/18–2018/19 kickoffs are 00:00 UTC on the match date (no time in the source).

## Due in Phase 6 (automation / Supabase)
- [ ] **Confirm automated fetching with football-data.co.uk** before enabling the daily cron. Their data page
  says use is "intended for private individuals only, NOT commerical or data training products using automated
  bots/scrapers/AI" (see `docs/sources.md`). Consider emailing the owner (`contact.php`).
- [ ] **Make the default DB path work outside a source checkout.** `REPO_ROOT` in `src/oddsmaker/config.py`
  uses `Path(__file__).parents[2]`. For GitHub Actions and Supabase, rely on `DATABASE_URL` or add an override.
- [ ] **Postgres check of `jobs/validate.py`.** Check 7's raw-format test is SQLite-only; verify `DATE()` in
  check 5 on Postgres.
- [ ] Low priority: cache 404s for a day (`ingest/http.py`); pin dependency versions or add a lock file.
