# Phase 1 data report — historical backfill

Generated 2026-11-13 from `data/odds.db`, after running `python -m oddsmaker.ingest.football_data_uk`
and `python -m oddsmaker.jobs.validate`. Seasons 2017/18 to 2026/27 (in progress) for all five leagues.

## Headline findings

1. **Pinnacle stops in January 2026, not mid-2025.** Pinnacle pre-match (`PS*`) and closing (`PSC*`)
   columns are filled through 2025/26 until early-to-mid January 2026. After that they are empty for the
   rest of 2025/26, and the 2026/27 files have no Pinnacle columns at all. Last match with Pinnacle closing
   odds in each league:

   | League | Last Pinnacle closing |
   |---|---|
   | Ligue 1 | 2026-01-04 |
   | Premier League | 2026-01-08 |
   | La Liga | 2026-01-12 |
   | Bundesliga | 2026-01-14 |
   | Serie A | 2026-01-14 |

2. **Which closing columns to fall back to:** use **market-average closing (`AvgCH/AvgCD/AvgCA`)**, devigged.
   Use Betfair Exchange closing (`BFECH/BFECD/BFECA`) as a second opinion. Details are in the fallback section below.
3. **xG is almost missing, because Understat is down.** understat.com showed a "We will come back soon" page on
   every URL during this run, so the Understat backfill couldn't run. The ingest module is ready and fails
   gracefully. The only xG so far is football-data.co.uk's new `HxG/AxG` columns, which exist only for
   2026/27 (500 matches). This is tracked in `docs/TODO.md`, due in Phase 2.
4. **Shots are available as an xG stand-in.** Home/away shots and shots on target are stored for 16,610 of
   16,611 matches, from the cached CSVs with no new downloads. Two source rows have more shots on target than
   shots, which is impossible, and one match has no shots. The validator flags all three.
5. **The match data is clean.** All 50 league-season files loaded with every team name mapped. Every completed
   season has the expected match count, and there are no duplicates. A re-run inserts nothing (idempotent).

## Matches per league-season

| Season | EPL | La Liga | Bundesliga | Serie A | Ligue 1 | Total |
|---|---|---|---|---|---|---|
| 2017/18 | 380 | 380 | 306 | 380 | 380 | 1,826 |
| 2018/19 | 380 | 380 | 306 | 380 | 380 | 1,826 |
| 2019/20 | 380 | 380 | 306 | 380 | **279** ¹ | 1,725 |
| 2020/21 | 380 | 380 | 306 | 380 | 380 | 1,826 |
| 2021/22 | 380 | 380 | 306 | 380 | 380 | 1,826 |
| 2022/23 | 380 | 380 | 306 | 380 | 380 | 1,826 |
| 2023/24 | 380 | 380 | 306 | 380 | 306 ² | 1,752 |
| 2024/25 | 380 | 380 | 306 | 380 | 306 | 1,752 |
| 2025/26 | 380 | 380 | 306 | 380 | 306 | 1,752 |
| 2026/27 ³ | 100 | 119 | 81 | 110 | 90 | 500 |
| **Total** | 3,520 | 3,539 | 2,835 | 3,530 | 3,187 | **16,611** |

¹ Ligue 1 2019/20 was stopped by COVID. ² Ligue 1 went to 18 teams in 2023/24. ³ In progress, played matches up to 2026-11-08.

All other league-seasons match the expected 380 (20 teams) or 306 (18 teams). The current season has
20/20/20/18/18 distinct teams, as expected.

## xG coverage

| Seasons | Matches | With xG | % | Source |
|---|---|---|---|---|
| 2017/18 – 2025/26 | 16,111 | 0 | 0% | Understat unavailable (site down 2026-11-13) |
| 2026/27 | 500 | 500 | 100% | football-data.co.uk `HxG/AxG` (source `fdcouk`) |
| **All** | **16,611** | **500** | **3.0%** | |

The coverage target (95% of finished matches) **fails** until the Understat backfill runs. When it does,
`config/teams.yaml` needs `understat:` aliases. The ingest prints the exact Understat names and refuses to
guess, so this is a short, one-off mapping step.

## Closing-odds coverage by season (% of matches)

| Season | Pinnacle `PSC` | Betfair Exch. `BFEC` | Market avg `AvgC` | Market max `MaxC` | Bet365 `B365C` |
|---|---|---|---|---|---|
| 2017/18 | 99.9 | – | – | – | – |
| 2018/19 | 99.9 | – | – | – | – |
| 2019/20 | 100.0 | – | 100.0 | 100.0 | 100.0 |
| 2020/21 | 100.0 | – | 100.0 | 100.0 | 99.9 |
| 2021/22 | 100.0 | – | 100.0 | 100.0 | 100.0 |
| 2022/23 | 100.0 | – | 100.0 | 100.0 | 100.0 |
| 2023/24 | 100.0 | – | 100.0 | 100.0 | 100.0 |
| 2024/25 | 100.0 | 100.0 | 100.0 | 100.0 | 100.0 |
| 2025/26 | **51.3** | 93.7 | 100.0 | 100.0 | 100.0 |
| 2026/27 | **0** (no columns) | 100.0 | 100.0 | 100.0 | 100.0 |

"–" means the column doesn't exist in that season's file. 2017/18 and 2018/19 have pre-match max/average
odds from BetBrain (`BbMx*`/`BbAv*`) but no closing max/average, and only Pinnacle has closing odds.

Pinnacle closing by month in 2025/26 (all leagues): Aug–Nov 100%, Dec 99%, Jan 43%, Feb–May 0%.
Betfair Exchange closing also thins out late in 2025/26: 66% in April and 73% in May 2026.

## Recommended closing-line fallback

On the 2,650 matches where Pinnacle, Betfair Exchange, market average and Bet365 all have closing odds, each
line was devigged (multiplicative) and scored against results:

| Closing line | RPS | Mean abs. diff vs Pinnacle prob. |
|---|---|---|
| Pinnacle `PSC` | 0.19349 | – |
| Betfair Exchange `BFEC` | 0.19327 | 0.60 pp |
| Market average `AvgC` | 0.19338 | **0.54 pp** |
| Bet365 `B365C` | 0.19360 | 0.75 pp |

Over the longer 2019/20–2025/26 overlap (11,605 matches), Pinnacle scores 0.19512 and market average 0.19514.
The differences are at noise level, so falling back costs essentially nothing in accuracy.

**Recommendation:** for each match, use the first of these that exists:
1. Pinnacle closing `PSC*` (through about 14 Jan 2026)
2. Market-average closing `AvgC*`, which has 100% coverage from 2019/20, the closest match to Pinnacle, and no gaps
3. Betfair Exchange closing `BFEC*`, as a cross-check; it has gaps in spring 2026 and wide spreads on thin markets

Don't use `MaxC*` as a probability source. It takes the best price across many books, so its overround is
often below 1. It's useful only as "best available price". For 2017/18–2018/19, Pinnacle is the only
closing line, at 99.9% coverage.

For live pricing (Phase 4+), Pinnacle comes from The Odds API, so this gap only affects historical
benchmarking and CLV for January 2026 onwards.

## Odds stored

126,994 snapshots in `odds_snapshots` (source `fdcouk`). Bookmakers are `pinnacle`, `bet365`,
`betfair_exchange`, `market_max` and `market_avg`. The kinds are `pre_close`, stored at kickoff − 1 min, and
`closing`, stored at kickoff. The pre-match collection time isn't published, so kickoff − 1 min is an upper
bound that can't leak information; don't use it for line-movement timing. Triplets with a missing or ≤ 1.0 price are not stored. All stored prices are
within 1.03–80.0.

68 snapshots (0.05%) have implausible overrounds. Examples: a market_max closing triplet that sums to 0.42,
thin Betfair Exchange spreads up to 1.12, and a few Pinnacle closing lines just under 1.01. They are kept,
because the history is append-only, and they're listed by `jobs/validate.py`. Downstream devigging should
exclude them (see `docs/TODO.md`).

## Validation summary (`python -m oddsmaker.jobs.validate`)

| Check | Result |
|---|---|
| 1. Match counts (full league × season grid) | PASS |
| 2. Teams in current season | PASS |
| 3. Team names map to team_id | WARN: fdcouk fully mapped; Understat not checked (no data) |
| 4a. Odds in [1.01, 100], no NULLs | PASS |
| 4b. Overround per snapshot | WARN: 68 rows (0.05%) |
| 4c. Kalshi midpoints | SKIP (no Kalshi data yet) |
| 5. Duplicates | PASS |
| 6. xG coverage ≥ 95% | **FAIL**: 3.0% (Understat down) |
| 7. Consistency (status, scores, UTC kickoffs) | PASS |
| 8a. Results freshness | PASS (latest match 2026-11-08) |
| 8b. Live tables freshness | SKIP (no live pulls yet) |
| 9. Shots / shots on target | WARN: 1 missing, 2 with SOT > shots (source errors) |

The data-validator subagent also checked independently. Every CSV row is in the DB, scores match `FTHG/FTAG`,
and kickoffs match an independent Europe/London → UTC conversion. There are no orphan foreign keys, no
home = away rows, and Paris FC and Paris Saint-Germain are separate teams.

## Source notes

- Terms and robots.txt findings for both sources are in `docs/sources.md`. Note football-data.co.uk's
  statement that its data is "intended for private individuals only, NOT commerical or data training products
  using automated bots/scrapers/AI".
- football-data.co.uk: robots.txt allows all agents except named AI-training crawlers. We download the
  published CSVs with a descriptive User-Agent, ≥ 3 s apart. Completed seasons are cached permanently, and
  the current season is fetched at most once a day. The full backfill took 50 requests.
- Kickoff `Time` is UK local time. 2017/18 and 2018/19 have no time, so those kickoffs are stored at 00:00 UTC
  on the match date. That is earlier than the real kickoff, so it can't leak same-day information.
