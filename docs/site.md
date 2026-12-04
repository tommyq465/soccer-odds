# Website (Phase 7)

Streamlit app in `app/` (entry point `app/streamlit_app.py`), hosted free on Streamlit Community
Cloud. It reads only our Supabase database, through a read-only role, and makes no other network
calls. Database reads are cached for 5 minutes (`webui.CACHE_TTL`).

**Exception (owner decision, 2026-11-30): the site writes to exactly one table, `my_bets`**, from the
My bets page, through its own role `bets_writer` that can read and write that table and nothing
else (section 5). Every other page, and every other table, stays read-only through `site_reader`.
The site still calls no external API.

| Page | Shows |
|---|---|
| Home (default) | hero (site name, tagline, a faint pitch drawn in CSS), status strip (value bets now, matches priced in the next 7 days, finished matches tracked since the freeze, last updated), how it works in three steps with line icons, the next 4 kickoffs as compact cards with fair home/draw/away odds (each links to Matches), buttons to Value bets, Matches and Track record |
| Value bets | status strip (value bets now, matches priced, cost per $100: the average expected cost of a $100 bet over every Indiana price on the upcoming priced outcomes, with the average at the cheapest book; last updated); each current, unheld value bet as a large card: league and kickoff, match, pick, best Indiana price and book, fair odds, edge, quarter-Kelly stake, age of the deciding sharp price, review-agent sentence; below, a collapsed "All past value bets" table of every pick ever made, newest first (each match + outcome once, deduplicated separately before and after the freeze so Track record picks show at the same price), with price, fair odds, edge, closing price, CLV, score, result and the rules version it was made under ("v1 · 3%"); a notice under the header that the threshold changed from 3% to 1% on 2026-12-04 and that smaller edges are less certain |
| Matches | a day picker (All days, then each day with matches: "Today", "Tomorrow", "Fri 5 Dec", each with its match count across leagues; UTC days) that filters every league tab, a league with none that day says so; league tabs that stay put when the day changes; with All days, day headings ("Thursday 3 December") over a two-column grid of match cards (one column on phones): kickoff time and a countdown ("in 20 h"), the two teams, a thin bar split into our fair home/draw/away probabilities, and three outcome chips with our fair odds (large) and fair probability, and the best Indiana price and book (small). A value bet is a solid lime chip with a "value bet" pill, a held bet an outlined chip with a "held" pill, an edge ≥ MIN_EV without a fresh enough sharp price a pill with the edge ("edge +3.4%"); the sharp source and age in the fair-odds tooltip, or under the teams when older than 2 h. Details expander: the edge of each outcome, "Why this price" as labeled lines (Market, Models, Form, Team news, Line movement; fixed template, `webdata.why_this_price`), every book's price, line movement, injuries as of kickoff (shown records only, credited), news holds, review-agent sentence; "what this bet costs": each chip says what $100 costs at the best Indiana price ("costs $2.10 per $100", or "gains $3.40 per $100" above our fair odds), a line under the chips names the cheapest book for the match (lowest average over the three outcomes), and Details opens with a "What a $100 bet costs" table (every Indiana book × outcome, the cheapest per outcome in bold lime) |
| Sportsbooks | the Indiana books ranked by average cost of a $100 bet over the last 30 days of Odds API pulls before kickoff, each price measured against our latest fair probability made at or before it (`webdata.load_book_ranking`, `pricing/cost.py`): a one-paragraph explanation of a bookmaker's margin, tiles (cheapest, most expensive, the difference, prices compared), gradient bars (the cheapest in lime), and a table with rank, cost per $100, average margin and sample sizes (prices, matches, pulls); books with no prices in the window are named. Informational wording only |
| Track record | per pricing rules version (v1 = 3% from 2026-11-16, v2 = 1% from 2026-12-04; `picks.rules_version`, NULL = v1): a notice that the threshold changed from 3% to 1% and that smaller edges are less certain; the current version's picks counted from its own freeze date (each match + outcome once): ROI flat and quarter-Kelly, average CLV with coverage, beat-the-close rate, calibration of its picks and of all fair odds since 2026-11-16, settled picks; then each earlier version in its own labelled section ("Rules v1 · 3% edge · 16 Nov 2026 – 4 Dec 2026") with its own tiles and settled picks, as made, never re-scored |
| My bets | the owner's log of bets actually placed (one bettor, owner decision 2026-11-30: Streamlit does not tell the app who the viewer is without a separate sign-in setup, see below). At the top, a compact "Log a bet" card: league and match, then outcome, book, odds (in the format of the page's odds toggle; a signed number is refused in decimal mode), stake, date and time placed. Then one compact row of tiles and three tabs: Bets (the log, with column tooltips, and an "Edit or delete a bet" picker under it), Charts, and By book & league (click a row for its bets); the tabs keep their place when the page reruns. Tiles: bets (pending, void), W–L, total staked, profit, ROI on settled stakes, average CLV with coverage; breakdowns by book and by league with sample sizes; the log with our fair odds when each bet was placed, edge, closing fair price, CLV, result and profit, all worked out from the database when the page loads (`pricing/my_bets.py`, nothing derived is stored). The whole page, reading included, is behind the passphrase in the app's secrets (`[bets] passphrase`, owner decision 2026-11-30); other viewers see only the passphrase box |
| How it works | fair odds, Shin devig, edge, CLV, why w = 0, the three AI agents |

Page links in Streamlit's top bar (a menu on phones). Each page header (`webui.header`) has the
title and intro, one American/decimal toggle shared by all pages (`webui.fmt()`), and an
"Updated" line (newest prediction or snapshot; full time on hover). One-line footer on
every page: 21+, 1-800-GAMBLER, "For information only, not betting advice", and "Football data
provided by the Football-Data.org API." (football-data.org terms). Each page has at most one
sentence of intro; longer explanations are tooltips or on How it works.

Files: `app/streamlit_app.py` (entry point: navigation and chrome only; each page imports its own
modules when it runs, and a page that fails shows an error box while the other pages keep working),
`app/webchrome.py` (stylesheet, footer, the page-failed box and `stop()`; imports only Streamlit and
`webhtml`), `app/freshness.py` (the reload guard, below), `app/webdata.py` (all queries, no Streamlit,
tested in `tests/test_site.py`),
`app/webui.py` (engine, caching, formatting, page header, chart theme),
`app/webhtml.py` (every custom HTML snippet; escapes all text itself, tested), `app/views/*.py` (pages),
`app/static/` (`site.css`, the one stylesheet, and the Inter font with its licence),
`app/requirements.txt` (slim dependency list Streamlit Cloud installs),
`.streamlit/config.toml` (hides error details and the developer menu from visitors), `app/check_readonly.py`,
`app/betstore.py` (the My bets writes, every statement filtered by viewer), `app/check_bets_role.py`
and `app/check_pages.py` (CI).

**How the live site stays on the code on `main`** (2026-11-30 outage: ImportError `MyBet`, every
page down):
- `app/requirements.txt` does not install `oddsmaker`; the site imports it from the checkout
  (`src/` is put first on `sys.path`). Streamlit Cloud uses only the dependency file next to the
  entry point, so the root `pyproject.toml` is never installed there. A push updates the checkout,
  and with it the package.
- Streamlit keeps imported modules in memory for the life of the server and its own reloader only
  drops modules inside `app/` (and only while someone is viewing), so after a push the old
  `oddsmaker` stayed loaded. `app/freshness.py` fingerprints every `.py` file under `app/` and
  `src/oddsmaker` on each run and, when anything changed, drops all of those modules so they are
  read from disk again. It is re-imported on every run itself. No reboot is needed after a push.
- CI job `site` (`.github/workflows/ci.yml`): a clean Python 3.12 with only `app/requirements.txt`
  runs every page from the committed code (`python app/check_pages.py`). A red check means the
  push would break the live site.
- Pages end early with `webchrome.stop()`, never `st.stop()`: Streamlit drops anything drawn after
  `st.stop()`, so this draws the footer first.

## 1. Create the read-only database role (you, once)

In the Supabase dashboard: your project, **SQL Editor**, **New query**. Pick a long password
of letters and digits only (e.g. 32 characters from a password manager), put it in place of
`CHANGE_ME` below, and run:

```sql
create role site_reader with login password 'CHANGE_ME' connection limit 5;
alter role site_reader set default_transaction_read_only = on;
alter role site_reader set statement_timeout = '15s';
grant usage on schema public to site_reader;
grant select on all tables in schema public to site_reader;
-- tables the jobs create later (e.g. pick_explanations, on the first weekly review) too
alter default privileges for role postgres in schema public grant select on tables to site_reader;
```

Then **delete that query from the SQL Editor's saved snippets/history** so the password is not
kept there.

Check whether row-level security is on for any table (normally it is not, since the jobs
created the tables through SQLAlchemy):

```sql
select c.relname from pg_class c join pg_namespace n on n.oid = c.relnamespace
where n.nspname = 'public' and c.relkind = 'r' and c.relrowsecurity;
```

If it lists tables, the site sees no rows in them until you add, per table:
`create policy site_read on public.<table> for select to site_reader using (true);`

Also check Supabase's own API roles (free-tier-guard H1, 2026-11-28). The owner disabled the
Data API when creating the project; these queries confirm it stays harmless. Supabase can give `anon` and
`authenticated` full rights on new public tables, and without RLS anyone holding the project URL and
anon key could then read and write our tables through the Data API. We never use that API:

```sql
select grantee, table_name, privilege_type from information_schema.role_table_grants
where table_schema = 'public' and grantee in ('anon', 'authenticated');
```

If it returns rows, remove those rights (the jobs connect as `postgres` and are not affected):

```sql
revoke all on all tables in schema public from anon, authenticated;
revoke all on all sequences in schema public from anon, authenticated;
alter default privileges for role postgres in schema public
  revoke all on tables from anon, authenticated;
```

(Or switch the Data API off under Project Settings > Data API.)

## 2. Build the connection string (you)

Supabase dashboard, **Connect** (top bar), **Transaction pooler**. Copy that URI and change two
things: the user `postgres.<project-ref>` becomes `site_reader.<project-ref>`, and the password
becomes the one you chose. It looks like:

```
postgresql://site_reader.<project-ref>:<password>@<pooler-host>:6543/postgres
```

## 3. Test it locally (you, optional but recommended)

1. Copy `.streamlit/secrets.toml.example` to `.streamlit/secrets.toml` (gitignored) and put the
   URL from step 2 in it.
2. `python app/check_readonly.py`: it should print row counts, "write refused as expected"
   and `PASS`. It never prints the URL.
3. `streamlit run app/streamlit_app.py` and open the address it prints.

## 4. Deploy on Streamlit Community Cloud (you)

1. Push the branch with `app/` to GitHub (`main`).
2. Go to https://share.streamlit.io and sign in with GitHub (authorize access to the repo; for a
   private repo Streamlit asks for private-repo access).
3. **Create app**, **Deploy from GitHub** (made private in step 6): repository = this repo, branch = `main`,
   main file path = `app/streamlit_app.py`. Optionally pick a subdomain.
4. **Advanced settings**: Python version **3.12**; in **Secrets** paste:
   ```toml
   [database]
   url = "postgresql://site_reader.<project-ref>:<password>@<pooler-host>:6543/postgres"
   ```
5. **Deploy**. The first build installs `app/requirements.txt` (a few minutes). Later pushes to
   `main` redeploy automatically.
6. **Make the app private** (owner decision 2026-11-28, `docs/sources.md` "Website display"): in
   the app's **Settings > Sharing**, set "Who can view this app" to **Only specific people**, and
   invite by email only the course professor and the TA. They sign in with that email to view it.
   Never switch it to public without the new decision described in `docs/sources.md`.
7. Open the app and check each page. If a page says the database is not configured, recheck the
   Secrets box (Settings > Secrets in the app's menu).

Notes: the free plan puts an app to sleep after a period without visitors; the next visitor wakes
it (about 30 s). The site's database URL is only in Streamlit's secret store and your local
gitignored `secrets.toml`; never in `.env`, the repo or GitHub Actions.

## 5. My bets: the bets_writer role (you, once)

The My bets page writes to one table, `my_bets`, through a second role that can read and write
that table and nothing else. The site's `site_reader` role is not changed (and loses the SELECT it
would get on `my_bets` by default).

1. **Create the table.** With your `.env` `DATABASE_URL` (the jobs' admin URL), run
   `oddsmaker-init-db` once on your computer. It only adds missing tables (here `my_bets`); no data
   is changed. (The next scheduled job would also create it.)
2. **Create the role.** Supabase dashboard, your project, **SQL Editor**, **New query**. Pick a
   new long password of letters and digits only (not site_reader's), put it in place of
   `CHANGE_ME`, and run:

   ```sql
   create role bets_writer with login password 'CHANGE_ME' connection limit 3;
   alter role bets_writer set statement_timeout = '15s';
   grant usage on schema public to bets_writer;
   grant select, insert, update, delete on public.my_bets to bets_writer;
   grant usage on sequence public.my_bets_id_seq to bets_writer;
   -- only bets_writer touches the bets (site_reader got SELECT through the default privileges)
   revoke all on public.my_bets from site_reader, anon, authenticated;
   revoke all on sequence public.my_bets_id_seq from anon, authenticated;
   ```

   Then **delete that query from the SQL Editor's saved snippets/history**, as in step 1.
3. **Check the grants** (no password in this one):

   ```sql
   select grantee, table_name, privilege_type from information_schema.role_table_grants
   where table_schema = 'public'
     and grantee in ('bets_writer', 'site_reader', 'anon', 'authenticated', 'service_role', 'PUBLIC')
     and (grantee = 'bets_writer' or table_name = 'my_bets')
   order by grantee, table_name;
   ```

   Expected: only `bets_writer` rows, all on `my_bets` (SELECT, INSERT, UPDATE, DELETE), plus
   possibly `service_role` (Supabase's own server role, only usable with the service key, which the
   site never has). If `my_bets` is ever dropped and recreated, re-run the revokes in step 2.
4. **Connection string**: as in step 2, but the user is `bets_writer.<project-ref>` with the new
   password: `postgresql://bets_writer.<project-ref>:<password>@<pooler-host>:6543/postgres`.
5. **Pick a passphrase** for the page (at least 16 characters; the page refuses shorter ones;
   use your password manager). It is checked
   with a constant-time comparison and a 2 s wait after a wrong try.
6. **Test locally (recommended)**: add both to your gitignored `.streamlit/secrets.toml` (the
   layout is in `.streamlit/secrets.toml.example`), then run `python app/check_bets_role.py`. It
   should print `connected as bets_writer`, eight `ok:` lines and `PASS`, and it never prints the
   URL or writes a row.
7. **Streamlit Cloud**: the app's menu, **Settings > Secrets**, add below the `[database]` block:
   ```toml
   [bets_database]
   url = "postgresql://bets_writer.<project-ref>:<password>@<pooler-host>:6543/postgres"

   [bets]
   passphrase = "<your passphrase>"
   ```
   Save; the app restarts. Open My bets, unlock it with the passphrase and log a test bet.

Without `[bets_database]` the page says logging is not set up; without a `[bets] passphrase` of 16+ characters it
stays locked. Everything on the page (summary, breakdowns, the log and the forms) shows only after
unlocking; the unlock lasts for that browser session.

**Viewer separation.** The table has a `viewer` column and every read and write is filtered by
it, but today it is always `owner`: since Streamlit 1.42, `st.user` does not give the app a
Community Cloud viewer's email ("you can't use `st.user` to retrieve a user's Community Cloud
account email"; that needs `st.login` with an OIDC provider, which is a new dependency, Authlib, and
a Google Cloud OAuth client). The owner chose a single bettor with a passphrase (2026-11-30).
Per-viewer bets can be added later without a schema change.

**Rules for My bets** (`pricing/my_bets.py`, tested in `tests/test_my_bets.py`):
- fair odds when placed: our latest prediction made at or before the bet (`p_final`); none for a
  bet placed at or after kickoff; edge = p_final × price − 1.
- closing line: as `jobs/settle.py`: the last Pinnacle snapshot (else a Kalshi midpoint with every
  spread ≤ 6 cents) before kickoff, within 3 h of it and taken after the bet, Shin-devigged;
  CLV = price × p_close − 1. None until kickoff, and none for a bet placed after our last pull.
- result from the 90-minute score; postponed or cancelled = void (profit 0, no CLV). Profit
  stake × (price − 1) or −stake. ROI = profit / stake on wins and losses.
- times: "placed at" is entered and shown in the browser's time zone and stored in UTC; kickoffs stay
  in UTC as on every page.
- charts (`app/betcharts.py`, numbers from `pricing/my_bets.py`), between the summary tiles and the
  breakdowns, always shown once unlocked. A "Show charts for" picker charts all leagues together
  or one league (the tiles and tables always cover every bet). Each chart shows only with at least
  5 bets behind it; until then its card shows a progress bar ("3 of 5 settled bets so far"). Each
  chart has a "How to read it" line. The charts: profit
  over time (running profit of won and lost bets by date placed, with a dashed expected-profit line,
  the running sum of edge × stake when placed, 0 for a bet with no fair price); CLV per bet (one dot
  per bet with a closing line and the average of the last 10); ROI and average CLV by book; and a
  table by odds range (shorter than +100, +100 to +250, +250 or longer). Lime for actual results,
  grey for expected, red only for negative values.

## Design notes

- Midnight and lime palette (`.streamlit/config.toml` and `site.css`, 2026-11-30): page #0B0F14, cards and
  sidebar #141A21 with 1px #26303B borders and 12px corners, text #F5F7FA / #C9D1DB, muted #9AA4B2
  (6.9:1 on a card). Accent #C6F432 (with #0B0F14 text on it) only for value-bet chips, the main button,
  the selected page and odds toggle, links and the "our fair odds" chart line; league tabs and other
  selected controls stay white. Meaning colors, used only for their meaning: #FF6B6B for losses and
  negative edge / CLV, #F5B13D for the held tag. Lowest rendered text contrast 5.79:1. One stylesheet, `app/static/site.css`, inlined by `webchrome.styles()`;
  it must contain no `<` (Streamlit's sanitizer drops the whole style block; tested). Centered max width
  1120px, 8px spacing grid, type scale 12/14/16/20/28/36px, tabular numbers, small uppercase labels.
- Inline `<svg>` is stripped by Streamlit's sanitizer, so the Home pitch and step icons are URL-encoded
  SVG data URIs in `site.css` (no extra request).
- Font: Inter (variable woff2, SIL Open Font License) served from `app/static/` via
  `server.enableStaticServing` and `[[theme.fontFaces]]`, so the browser contacts no third party.
- Nothing depends on color alone: a value bet is a solid lime chip tagged "value bet", a held bet an amber
  outlined chip tagged "held", and negative numbers keep their minus sign.
- Tables share one style (`webui.table`): each column has a kind (odds, percent, money, signed money,
  count, result) that sets how it reads (+130 / 2.30, +8.9%, $50.00, +$96.25 / −$50.00); colour only
  for meaning (losses and negative numbers red, wins lime, pending and void grey); taller rows,
  muted header text and #26303B borders (`.streamlit/config.toml`). A number column without gaps keeps
  its numbers so it sorts as numbers; Streamlit draws a missing number as "None" whatever the styler
  says, so a column with gaps is shown as right-aligned text with '–'.
- Charts share one Altair theme (`webui.chart_theme`, used through `webui.chart`) and one signature look: 2px lines with round ends, dots with a ring in the background color, horizontal #26303B hairline gridlines only, no frame, Inter labels, legend below, dark card-style tooltips (`site.css`, `#vg-tooltip-element`), gradient glows under lines (`webui.fade`: lime fading down to zero above it, red fading up below it) and gradient bars (`webui.ramp`: faint at zero, solid at the tip). My bets (`app/betcharts.py`): profit with a glow and a hover crosshair (actual and expected profit in one tooltip) and its total labeled at the end; CLV dots with large hover areas and a glowing 10-bet average labeled at the end; gradient book bars. Track record: a lime calibration curve, dots sized by cases, over the dashed diagonal and a faint band 5 points either side. Matches line movement: the best price as a bright white line and our fair odds as a dashed lime line, each labeled with its latest price, other books as faint grey lines (names on hover).
- Custom HTML only where Streamlit has no element for it (cards, chips, tiles, labeled lines, footer);
  all of it comes from `app/webhtml.py`, which escapes every value (team, player and book names, scraped
  reasons, agent sentences) and links only http(s) URLs. The footer is full-contrast HTML.

- Read-only twice over (every page but My bets' own writes): the role has only SELECT (and read-only transactions by default), and the
  engine opens every transaction READ ONLY (`postgresql_readonly`).
- The site never imports the model stack: holds are read from stored `news_holds` rows (a pick is
  held when a stored hold for its match has `event_at` after the pick's `sharp_taken_at`, the
  `news_hold.events_after` rule); best prices use the latest Odds API pull and the validator's
  overround bounds, as `price_upcoming` does.
- Injuries are read by team and time, not by `match_id`. Team-news and ESPN rows older than 10
  days before kickoff are not shown (those sources never write a "back fit" row when a player
  drops out of the news); FPL rows have no cut-off (FPL writes an "available" row).
- "Why this price" is a fixed template over stored numbers (no LLM, no API): the devigged sharp
  price (`predictions.p_sharp_*`, Pinnacle or Kalshi), our Elo and Dixon-Coles models
  (`p_elo_*`, `p_dc_*`, stored since 2026-11-28; older predictions fall back to `p_model_*`, their
  average), each team's last five matches (team's goals
  first; a kicked-off match without a score says "score not in yet") and its home or away record
  this season, the shown absences with key players named and credited, and the favorite's move at
  the prediction's sharp book since our first snapshot of it. Missing parts are left out or say so.
- Review sentences come from `pick_explanations` (append-only, written by the weekly review after
  its number check). Bets made since the last weekly run show "No explanation yet".
