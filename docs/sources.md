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
  **Resolved (owner decision 2026-11-27):** football-data.co.uk is in no scheduled job; history refreshes
  stay manual, so no email was needed. The website is private (see "Website display").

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

## Live JSON APIs (Phase 4, checked 2026-11-19)

These are APIs, not HTML pages. All live calls go through `src/oddsmaker/ingest/api.py`: our descriptive
User-Agent, at least 3 s between calls to the same API, and a file cache (`data/cache/api/<source>/`) so a
re-run inside the cache window makes no request. Secrets (the Odds API key, the football-data.org token) never
appear in logs, exception messages or cache file names.

| Source | robots.txt (2026-11-19) | Calls per run | Cache |
|---|---|---|---|
| football-data.org v4 | 404 (none) | 2-3 (`/v4/matches`, 5 competitions, window split in ≤10-day chunks; a 3rd when the window reaches back for unfinished matches, max 14 days) | 30 min |
| ESPN site API | 403 Access Denied (the API host serves no robots file) | 1 per league per US-Eastern match date (~31 for the 12-day window) + 1 summary per match about to kick off | 6 h scoreboard, 10 min summary |
| FPL API | returns the site's HTML page (no robots rules for the API) | 1 | 1 h |
| Kalshi trade API | 404 (none) | 1 series discovery a day + 1 per league | 1 day / 5 min |
| The Odds API | n/a (paid-per-call API with a free tier) | 5 free `/events` + only the odds calls the budget rules allow | 10 min events; odds never cached |

**football-data.org.** Free tier: 10 calls/min with an `X-Auth-Token`. The docs ask clients to read the
rate-limit headers; confirmed on a live v4 response: `X-Requests-Available-Minute` and `X-RequestCounter-Reset`.
The client waits for the reset when one call or fewer is left and backs off on HTTP 429. Verified behaviour:
`dateTo` is exclusive, and `dateTo - dateFrom` may be at most 10 days (HTTP 400 otherwise). Usage guidance on
the docs: avoid crawling loops and polling more often than data changes. No terms of use on the documentation
pages.
*Terms (checked 2026-11-27):* https://www.football-data.org/terms returns 404; the terms are embedded on
https://www.football-data.org/client/register ("Last updated: June 1, 2018"). They state no non-commercial
rule. Clause 7.1 requires the attribution **"Football data provided by the Football-Data.org API"** in the
app or website (footer, about section or another visible place): the Phase 7 site must show it. Clause 2.3:
one API key per application (for a website, one domain). Clause 3.3: continually excessive or unfair use can
lead to cancellation (our daily job makes ~2 calls; the morning-after job ~1). Clause 6.1: developer
credentials may not be stored in code repositories of open-source projects (ours live only in `.env` and
GitHub Actions secrets, never in the repo). Clause 9.1: after cancelling, the data may not be referenced on
the site. Clause 9.2: team logos/photos need the owners' consent (we show none). The free plan includes no
odds (a paid add-on we do not use).

**ESPN.** Undocumented public API used by ESPN's own site. `scoreboard?dates=YYYYMMDD` takes one date (a range
returns HTTP 400). Schema surprises are logged and skipped, never fatal. Only used for fixture cross-checks and
confirmed lineups.
*robots.txt decision (2026-11-19):* `site.api.espn.com/robots.txt` answers 403 Access Denied, i.e. the JSON API
host publishes no crawler rules (our HTML client `ingest/http.py` would treat a 403 as "disallow", but that client
is for HTML pages). CLAUDE.md lists this API as an approved source, and our use is small and polite: about
30 scoreboard calls per fixtures run cached 6 h, plus one summary per match in the hour before kickoff, 3 s
apart, failing gracefully. If ESPN ever publishes rules for this host, or the volume needs to grow, re-check.

**FPL.** `bootstrap-static` is the public endpoint the official game's site uses. One call per run.

**Kalshi.** Public market data, no key. Game series found by `tags=Soccer` and exact title
(see `ingest/kalshi.py`). Kalshi is a CFTC-regulated exchange, not a sportsbook; we read prices only.
About 6 calls per run (1 discovery call a day + 1 events call per league).
*Rate limit (checked 2026-11-27, https://docs.kalshi.com/getting_started/rate_limits):* "Unauthenticated public
requests are subject to separate limits. Authenticate requests where supported and back off on `429`." No
number is published for unauthenticated calls (the Basic authenticated tier is token-based, about 20
reads/s). Our use: at most ~6 calls per run, 3 s apart, once a day plus once per kickoff window (Phase 6
schedule, `docs/schedule.md`): a few hundred calls a month. `ingest/api.py` retries a 429 at most twice
with a wait. No Kalshi terms page was read for market-data reuse; we show derived probabilities only.

**The Odds API.** Free plan, 500 credits/month; our hard budget is 400 (see CLAUDE.md and `ingest/odds_api.py`).
Pinnacle confirmed available on 2026-11-19 (all 20 upcoming EPL events had a Pinnacle h2h price). Credits used
on 2026-11-19: 1 Pinnacle availability check, 5 `/participants` calls (one per league, to map every team name
exactly instead of guessing), 5 opening pulls = 11 of this month's 400. The /participants calls were one-off
and made outside the job's guard; no code calls that endpoint. Every call is logged to
the `odds_api_usage` table (Phase 6; `data/odds_api_usage.jsonl` before, imported once). Expected use with a 30-min cron (free-tier-guard simulation, 2026-11-19, after the
per-league dedupe fix): about 175 credits per 30 days (~22 opening + ~150 pre-close pulls, one per kickoff
window); ~40 windows/week would be about 200.

## Team-news pages (Phase 5, candidates checked 2026-11-19)

**Approved by the owner on 2026-11-27:** Sports Mole previews and the ESPN injuries JSON (see
`config/news_sources.yaml`). Conditions: store only extracted facts and the page URL, never article text, and
credit the source with a link on the site; handle ESPN's empty lists without errors. Sports Mole is read from one
index, `https://www.sportsmole.co.uk/football/preview/` (robots.txt re-checked 2026-11-27: `/football/preview/`
is not disallowed for `*`; only `/preview/preview-index/` is), following the one preview link per match whose
text or URL names both teams. The per-league hubs list only past previews, so they are not used.

The team-news agent fetches only pages listed in `config/news_sources.yaml`, and an entry needs the owner's
`approved_on` date. Fetching is done by `src/oddsmaker/ingest/pages.py` (Playwright): robots.txt checked for our
`oddsmaker` token, >= 3 s between page loads, our User-Agent, cached, each page at most once a day. Findings
below are from reading each site's robots.txt and terms on 2026-11-19 (via a web-fetch tool; short quotes):

| Site | Leagues | robots.txt (`*`) | Terms on automated access / reuse | Verdict |
|---|---|---|---|---|
| Sports Mole (sportsmole.co.uk) previews "X vs Y - prediction, team news, lineups" | all five | preview paths allowed; no crawl-delay; no AI-bot rules | no scraping or AI clause found; "You may use the Site only for personal, private, and non-commercial purposes"; broad reproduction ban (we store extracted facts, not text) | **best candidate** (static HTML, prose team news + predicted XI); index page -> per-match previews |
| ESPN injuries JSON (`site.web.api.espn.com/.../soccer/{eng.1..fra.1}/injuries`) | all five | n/a (API host) | ESPN terms not checked; same undocumented API family CLAUDE.md already approves | **candidate**, but every league returned `"injuries": []` on 2026-11-19, so the schema is unverified; would be a JSON source, not a Playwright page |
| PhysioRoom EPL injury table | EPL only | allowed | "You must not reproduce, duplicate, copy or resell any part of our website"; no scraping clause | possible, but EPL is already covered by FPL and the table looked stale (titled 2025/26) |
| Premier League official injury page | EPL | allowed | bans "creating a database ... that includes material downloaded" from the site | **no** |
| Bundesliga official team-news articles | BUN | allowed (even AI bots) | Terms 6.2: "Any automated programmes, applets, bots or similar technologies may not be used to access, analyse or download the content" | **no** |
| RotoWire injury report / lineups | all five | allowed | Art. VI bans "access, collect, harvest, or extract ... by any automated means"; Art. VII bans AI use | **no** |
| Sportsgambler injuries | 4-5 leagues | allowed | bans automated access and AI use (quotes from a summary; not verified verbatim) | **no** |
| LaLiga official | LALIGA | `Crawl-delay: 30` | personal, non-commercial use only | no injury page found |
| Ligue 1 / Lega Serie A official | LIGUE1 / SERIEA | allowed | reproduction needs written authorisation (Ligue 1); Serie A terms not retrieved | no injury page found |
| Premier Injuries, Transfermarkt, BBC Sport | - | could not be read (HTTP 403 / fetch refused) | unknown | not proposed |

## Groq (LLM provider; data terms checked 2026-11-28)

**Use:** the team-news, data-QA and review agents call GroqCloud on the free plan (`openai/gpt-oss-120b`,
fallback `openai/gpt-oss-20b`). We send the team-news section of a Sports Mole preview (team-news agent), failed
validation rows (data-QA) or our own computed figures (review). No credentials and no personal data beyond
footballers' names and injury status.

**Which document applies:** API inputs and outputs are covered by the **GroqCloud Services Agreement**
(https://console.groq.com/docs/legal/services-agreement, last modified 2026-06-22) and the **Customer Data
Processing Addendum** (https://console.groq.com/docs/legal/customer-data-processing-addendum, effective
2025-10-15). The website Terms of Use (https://groq.com/terms-of-use) say they "do not apply to you in connection
with your use of Groq's cloud services". The Privacy Policy (https://groq.com/privacy-policy, effective
2025-11-12) says it does not apply to Customer Data.

**What they say (short quotes, read via a web-fetch tool):**
- **No training:** "Groq is not permitted to use Inputs or Outputs for training or fine-tuning any AI Model
  Services or other models" unless the customer allows it (Services Agreement 4.2). The page doesn't limit
  this to paid plans.
- **Retention** (https://console.groq.com/docs/your-data): "By default, Groq does not retain customer data
  for inference requests." Inputs and outputs may be logged temporarily, only to troubleshoot reliability or
  investigate suspected abuse, and "These logs are retained for up to 30 days". Data is stored in Google Cloud
  in the United States.
- **Zero data retention:** the your-data page says "All customers may enable Zero Data Retention (ZDR) in Data
  Controls settings". The Services Agreement says "Eligible Customers" may. The two pages disagree; the Console
  shows whether our account can switch it on.
- **Free plan:** no page found treats free-plan inputs or outputs differently for training, retention or
  access. "Certain Cloud Services ... may be designated as fee-free" (5.1). From a summary of the agreement's
  second half, not read verbatim: liability for free and beta services is capped, and free services carry no
  indemnity (14.2, 15.3(c)).
- **Content rights:** the customer "represents and warrants that it and its Authorized Users have all rights,
  licenses, and permissions required" to submit Inputs (4.2).
- **Other conditions:** users must be 18 or older. The Acceptable Use Policy
  (https://console.groq.com/docs/legal/ai-policy) bans illegal or infringing use and "automated decisions that
  have a material detrimental impact on individual rights without human supervision in high-risk domains"
  (including finance). The agreement bans use "in a manner intended to avoid incurring Fees" (6.3).
- **Access:** sub-processors are allowed under the DPA (list at https://trust.groq.com/subprocessors, not read).
  Employee access "follows the principle of least privilege". No page read mentions human review of
  prompts, except the abuse/reliability logs above.

**How our use compares:**
- Training: Groq may not train on the Sports Mole text we send, and by default it isn't kept.
- Content rights: this is the one point that needs the owner's judgment. We send Sports Mole's own text to a
  third-party processor so that facts can be extracted. That fits "personal, private, and non-commercial" use
  (a private student project; facts are stored, the text isn't kept or republished), but Sports Mole's terms
  don't mention processing by a service provider. Sending only the team-news section, as now, keeps the
  excerpt as small as possible.
- Acceptable use: no automated decisions about people. The site gives information, not bets placed for anyone.
- Fees: the fallback model is not fee avoidance. It uses one account and one key, and Groq publishes a
  separate daily limit for each model (`docs/schedule.md`).
- Models: `gpt-oss-120b/20b` are production models, not beta. A beta model could fall outside the DPA
  (Services Agreement 3.6).

**Owner actions (open):** turn on Zero Data Retention in the Groq Console (Data Controls) if the account is
eligible: it removes the 30-day logs, and we use neither batch nor fine-tuning. Confirm that sending the
Sports Mole team-news section to Groq is acceptable (see above).

## Website display (Phase 7, owner decision 2026-11-28)

The Streamlit site shows Sports Mole and ESPN injury facts (extracted facts only, each with a link to its source)
next to FPL data. Sports Mole's terms allow use "only for personal, private, and non-commercial purposes" and ban
reproduction, and ESPN's terms for public display were never checked (free-tier-guard M1, 2026-11-28).

**Decision (owner, 2026-11-28):** the Streamlit Community Cloud app is **private**, viewable only by people the
owner invites by email (the owner, the course professor and the TA), so the site stays personal and
non-commercial (a university project). Conditions:
- No public link: the app's sharing setting stays "only specific people", and no one is invited beyond the
  course staff without re-checking these terms first.
- The site still never shows article text: only player, status, a short reason (<= 80 chars), expected return
  and a credit link (`config/news_sources.yaml` storage rule).
- Making the app public would need a new decision: drop the Sports Mole / ESPN facts (show FPL only), or get
  permission from Sports Mole and check ESPN's terms. Odds shown from The Odds API and Kalshi would also need
  their terms checked for public display.
