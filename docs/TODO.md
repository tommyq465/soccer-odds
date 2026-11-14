# TODO

Deferred items. Check this file at the start of every phase.

## Due in Phase 1 (historical backfill)
- [ ] **Enforce append-only history.** `odds_snapshots` and `predictions` (`src/oddsmaker/db/models.py`)
  rely on convention only; nothing stops an UPDATE or DELETE. Add insert-only write helpers that
  ingest jobs must use, plus a test that asserts existing rows are never modified.
  Source: free-tier-guard review of Phase 0.

## Due in Phase 6 (automation / Supabase)
- [ ] **Make the default DB path work outside a source checkout.** `REPO_ROOT` in
  `src/oddsmaker/config.py` uses `Path(__file__).parents[2]`, which only works from a source checkout.
  For GitHub Actions and Supabase, rely on `DATABASE_URL` or add an env or cwd-based override.
  Source: free-tier-guard review of Phase 0.
