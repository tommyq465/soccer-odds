# Data sources: robots.txt and terms of use

Record what each source allows before we fetch from it. Re-check when a source changes, or once a season.

## football-data.co.uk (checked 2026-11-13)

**Use:** historical results, match stats (shots) and odds CSVs: `https://football-data.co.uk/mmz4281/{season}/{div}.csv`.

**robots.txt** (`https://football-data.co.uk/robots.txt`): `User-agent: *` with an empty `Disallow:`, so all paths
are allowed for general agents. It disallows `/` for named AI crawlers: GPTBot, ChatGPT-User, Google-Extended,
Anthropic-AI, Claude-Web, ClaudeBot, PerplexityBot, Applebot-Extended, CCBot, Meta-ExternalAgent, Diffbot and
Omgilibot. Our client identifies as `oddsmaker/0.1 (...)` and checks robots.txt on every uncached request
(`src/oddsmaker/ingest/http.py`).

**Terms.** The site has no separate terms-of-use page. The relevant statements are:

- Data page (`https://football-data.co.uk/data.php`), verbatim:
  > "Football-Data provides the football bettor with historical computer-ready (Excel/CSV) football results,
  > match statistics and betting odds data for use with spreadsheet applications, to help with the development
  > and analysis of football betting systems. What's more, it's all FREE, however its use is intended for
  > private individuals only, NOT commerical or data training products using automated bots/scrapers/AI."
- Disclaimer page (`https://football-data.co.uk/disclaimer.php`): a liability disclaimer. The site doesn't
  guarantee correctness, the data isn't betting advice, users bet at their own risk, and under-18s must not
  gamble. It says nothing about reuse or redistribution.

**How our use compares:**

- We're a private individual's non-commercial university project, analysing a betting model, which is the
  site's stated purpose.
- We don't train AI or LLMs on the data. The LLM agents never receive these CSVs, and the statistical models
  (Dixon-Coles etc.) are fitted locally.
- Downloads are by script, but polite. The full 10-season backfill was 50 requests, 3 s apart, cached
  permanently. The current season is fetched at most once a day.
- **Open question for the project owner:** Phase 6 plans a scheduled (cron) daily download, and Phase 7 a
  public website showing derived numbers (fair odds, not the raw CSVs). The phrase "automated bots/scrapers"
  could be read to cover a scheduled job. Consider emailing the site owner via `contact.php` to confirm a
  once-a-day automated fetch for a non-commercial student project is fine, before enabling the cron job.

## Understat (checked 2026-11-13; terms unverified)

**Use:** match xG via the `soccerdata` package (`getLeagueData` JSON endpoint, one request per league-season).

**robots.txt / terms:** couldn't be read. On 2026-11-13 every URL on understat.com, including `/robots.txt`,
returned the maintenance page ("We will come back soon") with HTTP 200. A web search found no Understat
terms-of-use page, only third-party scrapers and client libraries, which aren't Understat's policy. Our client
treats an HTML robots response as "no rules", but **before the first successful Understat ingest, read
robots.txt and any terms or footer page and update this section.** If they forbid automated access, don't run
`ingest/understat.py`.

**Etiquette in code** (`src/oddsmaker/ingest/understat.py`):

- Plain `requests` session with our User-Agent, not a browser fingerprint.
- At least 3 s between requests, and robots.txt is checked.
- No requests when the cache is fresh; completed seasons cached forever, the current season at most once a day.
- The run stops on the first failure.
