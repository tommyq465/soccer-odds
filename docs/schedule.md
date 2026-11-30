# Schedule (Phase 6)

All jobs run on GitHub Actions (`.github/workflows/`) against Supabase Postgres (`DATABASE_URL` secret).
Times are UTC. Every workflow calls one runner, `python -m oddsmaker.jobs.run <pipeline>`. Every step is
idempotent, so a failed run can just be re-run. A failed step doesn't stop the later steps; the run then
exits 1 and the workflow opens a GitHub issue (or comments on the open one for that workflow).
football-data.co.uk is in no scheduled job (its terms); history refreshes stay manual.

## Jobs

| Workflow | Trigger (UTC) | Steps | Odds API credits / month | Groq tokens / day | Actions minutes / month |
|---|---|---|---|---|---|
| `tick` | `7,37 9-20 * * *` (every 30 min, 09:07-20:37) | gate; if a kickoff is 45-75 min away: lineups, Odds API pre-close pull for those leagues, Kalshi, `price_upcoming` (news holds from stored team-news rows) | ~90-155 (1 per league per kickoff window) | 0 | ~930 |
| `early-odds` | `20 0,6,12,18 * * *` (every 6 h) | gate; if a league has an unpriced kickoff within 72 h and no pull in 24 h: opening pull (covers 5 days), `price_upcoming` | ~30-40 (about 1 per league per round, plus midweek rounds) | 0 | ~140 |
| `daily` | `15 6 * * *` | fixtures + yesterday's results (football-data.org, ESPN), FPL injuries, Kalshi, team news for kickoffs in the next 36 h, `validate --strict` (data-QA agent on a FAIL); commits `reports/qa/` | 0 | avg ~20,000-26,000, busiest day ~80,000-90,000 (team news, measured ~3,100 per match) + data-QA only on a new FAIL (~5,000) | ~350 |
| `settle` | `40 5 * * *` | gate; the morning after a round: results, settle picks + CLV, refit models | 0 | 0 | ~60 |
| `weekly` | `0 8 * * 2` (Tuesday) | review agent; commits `reports/weekly/` | 0 | ~6,000 once a week | ~15 |
| `ci` | every push and pull request (not scheduled) | `ruff check .` and `pytest` (offline: the tests build their own SQLite databases; no secrets) | 0 | 0 | ~4 per push to `main` or PR update (billed only if the repo goes private; not in the totals) |
| **Total** | | | **~120-195** (hard cap 400; guard refuses beyond it) | **under 200,000 per model per day** | **~1,500** |

### Why these triggers
- **tick**: kickoffs in the five leagues fall between 10:00 and 21:15 UTC (2023/24-2025/26 data), so the
  pre-close band (45-75 min before) is always inside 09:07-20:37. Minutes :07/:37 avoid the busy top of
  the hour, when GitHub may delay or drop scheduled runs. The gate decides on the run's *scheduled* slot, so
  a run that starts 15 min late makes the same decision. If a run is dropped, the next tick catches the
  window 20-45 min before kickoff (lineups are out by then). It never pulls the same window twice: a pull
  after kickoff - 80 min counts, and `odds_api` refuses a forced pull within 40 min of the last one.
- **early-odds**: every 6 h means the opening pull lands 66-72 h before the first kickoff of a round.
- **daily** at 06:15: team news covers kickoffs up to 18:15 the next day, so every match is read once a
  day or two before kickoff. A preview whose team-news section hasn't changed since it was read is not
  sent again (hash in `job_state`), so a match that falls in two consecutive windows normally costs one
  call. Sports Mole pages load at most once a day, even across re-runs (`job_state` fetch dates).
- **settle** runs its gate every morning but goes only when matches were played since the last settle and
  nothing kicks off in the next 18 h (e.g. Tuesday after a Fri-Mon round), or when finished picks have
  waited more than 3 days.
- **weekly** Tuesday 08:00, after the weekend round has settled at 05:40.

## Odds API credits
Each paid call is 1 credit (`markets=h2h`, 10 bookmaker keys). The 2024/25 season had 87-154
league-kickoff windows a month (mean ~129): that's the pre-close count. Opening pulls are about one per
league per round. Expected: ~120-195 credits/month, below our hard budget of 400 (the free plan has 500).
The guard (`ingest/odds_api.CreditGuard`) reads the `odds_api_usage` table, so it works on a fresh runner.
It refuses a call when `x-requests-remaining` < 50, when used + planned > 400, or when this month's pace
projects past 400. The free `/events` calls cost 0 and are checked (`x-requests-last`). Historical-odds
endpoints are never called.

## Groq tokens (free plan: 30 requests/min, 8,000 tokens/min, 1,000 requests/day, 200,000 tokens/day per model)
- Team news: one call per match with a Sports Mole preview (plus a retry when the reply fails validation).
  Measured with `openai/gpt-oss-120b` on the same 9 EPL previews, the same day (2026-11-28):

  | reasoning effort | records | quotes verified | tokens / match | minutes (9 matches) |
  |---|---|---|---|---|
  | low | 83 | 53 (64%) | 2,624 | 3.3 |
  | medium | 86 | 53 (62%) | 4,311 | 6.9 |

  Low effort found almost the same records, verified as many quotes, and used 39% fewer tokens in half
  the time, so production uses it (`GROQ_REASONING_EFFORT=low`). (An earlier medium run, on older preview
  text, verified 87%; verification depends on the text more than on the effort level.) A month has ~180-200 matches, about
  6-7 new previews a day on average and up to ~25 on the busiest day (Friday's run covers Friday
  evening and all of Saturday).
- **Measured in production** (daily run #4, 2026-11-28, started 17:15 manually, so its 36 h window held
  Saturday evening and all of Sunday: 29 matches, all read for the first time, like a busiest day):

  | | 120b | 20b (fallback) | total |
  |---|---|---|---|
  | calls (first tries + retries) | 31 (25 + 6) | 6 (4 + 2) | 37 (29 + 8) |
  | tokens (input + output) | 75,916 | 13,677 | **89,593** |
  | tokens per call / per match | | | 2,421 / **3,090** |

  8 of 29 matches needed a retry, almost all from the squad check (a named player not in the team's current
  squad, or a source URL from another match); each retry costs ~2,000 tokens and ~20 s. The run stored 192
  team-news rows for 29 matches (113 verified and shown, 79 hidden) and wrote no news holds.
  The switch to 20b after 25 matches was a one-off: 120b's rolling 24 h total also held ~106,000 tokens from
  the reasoning-effort measurements at 03:00 that morning (181,885 + reserve > 200,000). On its own a
  29-match run uses under half of one model's daily quota.
- Budget guard: before each match, the agent checks the model's tokens used in the last 24 h (the
  `llm_usage` table, so it works on a fresh runner). It keeps 15,000 tokens in reserve for the review
  and data-QA agents. If `gpt-oss-120b` is low it switches to `openai/gpt-oss-20b` (its own 200,000/day
  quota). If both are low, the remaining matches (furthest kickoffs) are deferred to the next run.
- Review: one call a week (~6,000 tokens). Data-QA: only when validation FAILs with a new signature.
  Both check the budget first and use the fallback model the same way.
- The fallback is not quota stretching: one account and one key; Groq publishes a separate daily limit
  for each model, and the owner chose this fallback (2026-11-27).
- Known gaps: the client paces tokens/min from prompt size plus the last reply's size; if Groq counted
  the requested `max_completion_tokens` (4,096) against the 8,000/min limit, long prompts would get 429s,
  which the client waits out (short retry-after) or fails fast (long). Tokens spent on a call that ends in
  an HTTP error are not logged (rare; the 15,000-token reserve covers it).

## GitHub Actions minutes
GitHub bills each job in whole minutes (rounded up). A tick that exits at the gate should take about
30-40 s (checkout, setup-python without the pip cache, a 4-package install, one DB query) and bill 1
minute. The pip cache is restored only once the gate says go. If gate-only runs take over 60 s they bill 2
minutes, which adds ~630 minutes and goes over the private allowance (then use option 1 or 2 below).

**Measured so far (2026-11-28):**
- **early-odds** (scheduled, active: 5 free `/events` calls, 5 paid odds calls, 45 predictions): **2 min**.
  It was the 12:20 slot and started at 15:37, 3 h 17 min late (GitHub delays scheduled runs under load;
  the early gate's "no pull in 24 h" rule doesn't depend on the slot).
- **daily** run #4 (29 matches, busiest-day size): **21 min**. Phases, from database timestamps:

  | phase | time | why |
  |---|---|---|
  | checkout, Python, `pip install -e .`, Chromium | ~1.5-2 min | full dependency install + Playwright browser |
  | fixtures | ~2 min | football-data.org + ESPN scoreboards, 3 s apart |
  | FPL, Kalshi | ~0.4 min | |
  | team news: ESPN injuries, rosters, 30 Sports Mole pages | ~2.8 min | 3 s between page loads, plus rendering |
  | team news: Groq | **~14 min** | 37 calls; Groq's 8,000 tokens/min limit allows ~3 calls a minute |
  | validate, commit reports | ~0.5 min | |

  The Groq phase is the limit, not our code: 89,593 tokens at 8,000/min need at least 11.2 min, and
  the client ran at ~80% of that (6,000-7,000 tokens a minute). So daily costs about **7 min fixed plus
  ~0.5 min per match read**: ~10 min on an average day (6-7 new previews), ~19-21 min on the busiest.
  Over a month: 30 × 7 + ~190 matches × ~1.3 reads (a changed preview is read again) × 0.48 + rounding
  ≈ **350 min**. Even if every day took 21 min, daily would be ~630 min and the total ~1,780.

| Workflow | Runs / month | Billed minutes per run | Minutes / month |
|---|---|---|---|
| tick, gate only | ~630 | 1 (estimate, not yet measured) | ~630 |
| tick, active | ~100 | ~3 (full install from the pip cache, ~15-25 API calls 3 s apart, pricing) | ~300 |
| early-odds | ~120 (~20 active) | 1 / 2 (active measured) | ~140 |
| daily | ~30 | ~10, ~21 on the busiest day (measured) | ~350 |
| settle | ~30 (~10 active) | 1 / ~3 | ~60 |
| weekly | ~4 | ~3 | ~15 |
| ci | one per push to `main` or PR update | ~4 (estimate) | not in the total: 0 while the repo is public; if private again, ~40 pushes a month would add ~160 |
| **Total** | | | **~1,500** |

**Update 2026-11-28 (Phase 8):** the repository is now **public** (option 1 below), so standard
GitHub-hosted runners bill 0 minutes. The first gate-only tick took 0.3 min (17:28 UTC). The budget
below matters again only if the repository goes back to private.

A **private** repository on GitHub Free includes $12 of Actions compute a month, about **2,000 Linux
minutes**. The estimate is **~1,500**, so it fits, with ~25% headroom. Daily alone can't push it over;
the biggest unknown is the ~630 gate-only ticks (1 vs 2 billed minutes each). Busy months (December,
congested fixture lists) run higher. Check the tick timings and Settings → Billing → Usage after the
first week.

**Options if it runs over** (none needs a paid plan):
1. **Make the repository public.** Standard GitHub-hosted runners are free in public repositories, so the
   whole schedule costs 0 minutes. No secrets are in the code (they are Actions secrets and `.env`, which
   is gitignored); fork pull requests can't read secrets; workflow logs become public (they print no
   secrets, which GitHub also masks; the setup action also masks the database host and user, which a
   connection error would print on their own). Pre-publication scan (2026-11-28): no real key, database
   URL, password or personal email in any commit; test fixtures (Sports Mole-style page, FPL, football-data
   rows) are synthetic. Caveat: GitHub disables scheduled workflows in a public repo after
   60 days without repository activity. The weekly report commit counts as activity.
2. **Trim weekday tick hours** to `7,37 15-20 * * 1-5` plus the full range on weekends. Saves ~270
   minutes, but misses the rare weekday daytime kickoffs (Boxing Day, Easter Monday: about 7 a season).
3. **Run early-odds twice a day** (`20 0,12 * * *`). Saves ~60 minutes; the opening pull lands 60-72 h
   before the round.
4. **Shorten daily's Groq phase** (code change): drop the records that fail the squad check instead of
   retrying the whole match. That would have saved 8 of 37 calls (~17,000 tokens, ~3 min) on run #4, so
   about 60 min a month; the cost is losing the retry's chance to recover a misattributed player.
5. Paying for extra minutes is **not** an option (free tools only).

## Other free-tier limits to watch
- **Supabase Free:** 500 MB database (the copied history is ~25 MB as SQLite), 5 GB egress a month
  (`validate` reads all odds rows daily, ~10 MB; pricing reads match history, ~2 MB per active tick: well
  under 1 GB/month). Free projects pause after a week of inactivity; the scheduled jobs keep it active.
- **football-data.org:** 10 calls/min; we make ~2 per daily run and ~1 per settle run, up to 3 while catching up on missing results (window reaches back up to 14 days).
- **ESPN / FPL / Kalshi:** public JSON, 3 s between calls; see `docs/sources.md`. Their file caches only
  last within one run on GitHub (each runner starts with an empty disk), so call volume is set by the
  cron and the gates, not by the cache windows.
- **Odds API failures:** a paid call that errors is still logged as 1 credit and a pull, so the gate never
  retries the same window at once; a call the credit guard refuses fails the run (an issue opens).
- **Pages:** Playwright loads only the page itself and same-site scripts/XHR; images, fonts, styles, ads
  and third-party hosts are blocked, so the 3 s spacing covers every request.
