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
- [ ] **Phase 5:** read w / MIN_EV from `config/pricing.yaml`. `MIN_EV` in `.env` (`Settings.min_ev`) also
  exists; decide which one wins (suggest: `.env` overrides the fitted value only when set).
- [ ] **Live p_sharp fallback is the Kalshi midpoint** (CLAUDE.md). The backtest used the Betfair Exchange
  and then the market average instead, because there is no Kalshi history.
- [ ] **Phase 2 benchmark still uses multiplicative devig** (`backtest/benchmark.py`,
  `reports/backtest.md`). Optional: switch it to `DEFAULT_DEVIG` and regenerate the Phase 2 report
  (then rerun the leakage-auditor).
- [ ] **Best-price results are an upper bound.** football-data.co.uk's `Max*` covers far more books than our
  nine. Once Phase 4 collects real snapshots, measure ROI/CLV on our own books' prices.

## Due in Phase 6 (automation / Supabase)
- [ ] **Confirm automated fetching with football-data.co.uk** before enabling the daily cron. Their data page
  says use is "intended for private individuals only, NOT commerical or data training products using automated
  bots/scrapers/AI" (see `docs/sources.md`). Consider emailing the owner (`contact.php`).
- [ ] **Make the default DB path work outside a source checkout.** `REPO_ROOT` in `src/oddsmaker/config.py`
  uses `Path(__file__).parents[2]`. For GitHub Actions and Supabase, rely on `DATABASE_URL` or add an override.
- [ ] **Postgres check of `jobs/validate.py`.** Check 7's raw-format test is SQLite-only; verify `DATE()` in
  check 5 on Postgres.
- [ ] Low priority: cache 404s for a day (`ingest/http.py`); pin dependency versions or add a lock file.
