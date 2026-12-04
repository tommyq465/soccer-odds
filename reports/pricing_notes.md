## Reading the results

- **The model adds nothing to the sharp price yet.** Any weight on it makes the training RPS worse, so
  w = 0 and our fair odds are the devigged sharp price. This follows from Phase 2, where every model was
  well behind the market. Which model counts as p_model (the Elo and Dixon-Coles average edged out Elo on
  the training seasons) therefore changes nothing in this report.
- **There is no evidence of a profitable rule.** The best-price bets lost 16.7% at flat stakes and the
  interval runs from a clear loss to a small profit. Bet365 alone gave 24 bets in more than two seasons,
  far too few to say anything.
- **The positive best-price CLV should not be read as an edge.**
  - The rule picks the most out-of-line price on the board. Some of those are stale or mistaken prices
    that could not have been bet for real money.
  - The best price is taken over far more books than our seven.
  - Longshots still lost badly: above a price of 5.00 the best-price bets were expected to win about 17
    times and won 8. Bets priced 3.00–5.00 did slightly better than expected. With 386 bets this could
    be bad luck, but it argues against trusting longshot "value" from this rule.
- **Shin is now the project default devig** (decided by the project owner on 2026-11-16 after the first
  version of this report, which used multiplicative). Shin scores slightly better than multiplicative on
  all four comparisons (each interval just touches zero) and takes more margin off longshots. Under
  multiplicative the same rule flagged about twice as many best-price bets (760), mostly longshots, and
  lost 14.7%. The switch was made after seeing test-season results under both methods, so the comparison
  between the two is not an out-of-sample test. Neither method shows a profit.
- **MIN_EV stays at 3%.** For best prices a 1% threshold made the most training profit and came out best
  in about two thirds of the resamples, but its advantage over 3% is not clear of zero (95% CI −1.8 to
  +84.5 points of bankroll), so the default stays. An earlier draft of the rule simply took the most
  profitable training threshold; under multiplicative devig it picked 9.5% for best prices and 0% for
  Bet365, which is fitting noise, so it was replaced by the rule above. The test-season table shows every
  threshold so the effect of that choice is visible.
- **Pre-close prices are early prices.** football-data.co.uk collects them on Friday or Tuesday afternoon,
  a day or more before most kickoffs. The live tool will price about 60 minutes before kickoff, when books
  are closer to the sharp line, so expect fewer flagged bets there, not more.
- **Confidence intervals are a little too narrow.** They resample matches, but matches in the same round
  are correlated.
- **The Phase 2 report still uses multiplicative devig** for its closing-line benchmark
  (`backtest/benchmark.py`). CLV here uses the closing line devigged with Shin.

## Rules frozen on 2026-11-16

The pricing rules are frozen as of 2026-11-16 (decision of the project owner). From this date no rule
may be changed because of how it performed on 2024/25 or later matches.

- **What is frozen:** Shin devig; the sharp-price order (Pinnacle, then the exchange or Kalshi midpoint,
  then the market average); the blend p_final = w × p_model + (1 − w) × p_sharp with w fit by minimising
  RPS; the bet rule (EV ≥ MIN_EV and |p_final − p_sharp| ≤ 0.08, otherwise "check news"); the stake
  (0.25 × Kelly, capped at 2%); the MIN_EV selection rule described above; and the current values
  w = 0 and MIN_EV = 3% (`config/pricing.yaml`).
- **What is still allowed:** refitting w and MIN_EV with the same procedure on 2020/21–2023/24 only, for
  example when a new p_model (the xG model) exists; bug fixes that do not depend on results; new report
  tables.
- **Why:** two choices were already made after 2024/25+ results had been seen (the MIN_EV selection rule
  and the switch to Shin), so the backtest above is not a clean out-of-sample test. Results on matches
  played after 2026-11-16, collected live, are the true out-of-sample test of these rules.
- Any future exception must be recorded here with its date and reason, and results from before it must
  not be mixed with results after it.

### Exception 1 (2026-11-19): sharp-price age limit for value-bet decisions

- **Decision (project owner, 2026-11-19), made on principle, not from results.** No live result existed yet
  (the first live predictions were made the same day, before any of those matches kicked off), and no
  backtest number was looked at for this change.
- **Rule, value-bet decisions only:** a sharp price may judge a book's price only if it was taken within
  2 hours of that book price, on either side (before or after it, but always before the moment of the
  decision). Pinnacle first; otherwise a Kalshi midpoint taken within 2 hours whose three
  spreads are all ≤ 6¢; if neither exists, no pick for that outcome (flag `no_fresh_sharp`). The judging
  sharp price is used everywhere in the bet rule: p_final for the decision = w × p_model + (1 − w) ×
  p_sharp(decision), EV = p_final × price − 1, the 0.08 gap is measured against it, and the stake uses it.
- **Display is unchanged:** fair odds keep using the latest sharp price in the usual order, whatever its age.
  Its source and timestamp are now stored on each prediction (`predictions.sharp_source`,
  `predictions.sharp_taken_at`) so the site can show "as of". Each pick stores the sharp price that judged
  it (`picks.sharp_source`, `sharp_taken_at`, `p_sharp`), so its EV and stake can be recomputed from the
  database.
- **Why:** a stale sharp price (e.g. a Pinnacle opening price days old) compared with a fresh book price
  measures line movement, not value. The old order (Pinnacle regardless of age) was raised by the
  leakage-auditor on 2026-11-19 as a correctness risk, not a leak.
- **Unchanged:** Shin devig, the Pinnacle-then-Kalshi order, the blend and w = 0, MIN_EV = 3%, the 0.08 gap,
  quarter Kelly with the 2% cap. The backtest is unaffected: it has no live snapshots, and its football-data.co.uk
  pre-close sharp and book prices come from the same collection time.
- **Live and backtest decisions now differ.** The backtest's bet rule has no age check (its football-data.co.uk
  sharp and book prices share one collection time). Don't compare live EV/ROI with the frozen backtest's as if
  they came from the same rule; report them separately (as the freeze already requires).
- **Effective from** the first `price_upcoming` run after commit "Phase 4: live data" (2026-11-19). No live
  pick existed before it (0 picks), so there are no earlier live results to keep separate.
- Code: `features/live.decision_sharp` (`DECISION_MAX_AGE`, `DECISION_MAX_SPREAD`) and
  `jobs/price_upcoming.price_matches`; tests in `tests/test_price_upcoming.py`.

### Exception 2 (2026-11-19): news holds remove value bets after key-player news

- **Decision (project owner, Phase 5 instructions, 2026-11-19), made on principle, not from results.** No live
  pick had been settled and no backtest number was looked at.
- **Rule:** a value bet is held (no pick; flag `news_hold`) when key-player news for its match arrived after
  the sharp price that judged it: a key player's availability changes (FPL feed or team-news record, any
  confidence), or a confirmed lineup leaves a key player out of the XI who was not already known to be out.
  "Key" comes from the team-news agent's latest record for the player. The bet can stand again once a sharp
  price taken after the news judges the book price (the usual 2-hour decision rule).
- **Holds only remove bets.** They never create a pick, never change a probability, fair price, EV or stake, and
  the model (w = 0) is untouched. Low-confidence records may trigger a hold but are never shown as fact
  (`injuries.applied`; originally confidence >= 0.7, replaced on 2026-11-28 by the evidence check: a
  team-news record is applied only if its quote is found in the source and names the player).
- **Unchanged:** everything listed under exception 1. The backtest is unaffected (no news data, no LLM output
  for past matches).
- **Effect on live results:** from the first `price_upcoming` run after the Phase 5 commit. Holds are stored in
  `news_holds` (with the injury or lineup behind each), so live ROI/CLV with and without holds can be told apart.
- Code: `pricing/news_hold.py`, `jobs/price_upcoming.price_matches(events=...)`; tests in `tests/test_agents.py`.

### Live CLV definition (Phase 6 settle job; recorded 2026-11-28)

Not a rule change, but live CLV differs from the backtest's: `jobs/settle.py` measures it against the last
sharp snapshot (Pinnacle, then Kalshi; Shin devig) taken after the pick's prediction and within 3 h before
kickoff, not against football-data.co.uk's closing columns. A pick made at the final pre-kickoff pull has no
later snapshot, so its CLV stays empty. Report live CLV with its coverage, separately from the backtest.

## Rules v2 (2026-12-04): MIN_EV 1%

- **User decision, 2026-12-04:** lower the value-bet threshold from 3% to 1% as a new version of the
  frozen rules. v1 = MIN_EV 3%, frozen 2026-11-16. v2 = MIN_EV 1%, frozen 2026-12-04 (UTC). Nothing else
  changes: Shin devig, Pinnacle then Kalshi, w = 0, the 2-hour sharp-price limit, news holds, the 0.08 gap,
  the best Indiana price, quarter Kelly with the 2% cap.
- **This is not a fitted choice.** The frozen selection rule on the training seasons keeps 3% (1% made the
  most training profit but its advantage was not clear of zero), and 1% was chosen after the 3% report's
  test-season results, including its "Other thresholds" table, had been seen. So the test-season numbers at
  1% are not a clean out-of-sample estimate. The honest test of v2 is its live Track record from 2026-12-04.
- **Backtest at 1%** ([pricing_v2_1pct.md](pricing_v2_1pct.md); the 3% report [pricing.md](pricing.md) is
  unchanged), 2024/25 onward:
  best price across books 1,124 bets, flat-stake ROI −1.8% (95% CI −11.2% to +8.4%), CLV vs fair close
  +2.2% (+1.7% to +2.9%); Bet365 only 74 bets, ROI −6.7% (−49.5% to +41.1%), CLV −1.9% (−4.6% to +1.1%).
  Neither ROI can be told apart from zero. Compared with 3%: about 2.9× as many bets with a smaller CLV per
  bet (+2.2% against +3.7% at the best price).
- **Why smaller edges are less certain:** a 1% edge is about the size of the error in removing a bookmaker's
  margin, and the judging sharp price can be up to 2 hours old, so more 1% bets are noise.
- **History is kept:** every new pick stores `picks.rules_version` (NULL on older rows = v1). The Track record
  counts v2 picks only from 2026-12-04 and keeps the v1 picks (2026-11-16 onward, at 3%) in their own
  section, as made. Old matches are never re-scored at 1%. `config/pricing.yaml` records both versions
  (`rules_history`), and a refit of w keeps the user-set rules keys.

## Leakage audit

The `leakage-auditor` subagent reviewed the pricing backtest twice on 2026-11-16, before and after the
switch to Shin, and found **no leakage** both times. It confirmed that:

- closing odds enter only through `load_closing_for_evaluation` and `closing_fair_probs` and are used only
  by `add_clv` and the report tables, after the bets are fixed;
- bets are selected and priced from `pre_close` snapshots only, and none of the 68,970 pre-close
  snapshots is stamped at or after its match's kickoff;
- the p_model choice, w and MIN_EV are computed from the 2020/21–2023/24 rows only, and all 33,702
  prediction rows have a training cutoff at least 10 hours before kickoff;
- the devig method is a fixed setting; no code path picks it from results;
- an independent recomputation from the database, with its own Shin implementation, gave the same bet
  counts (386 and 24) and the same flat-stake ROI (−16.7% and −32.4%).

It raised one process risk, already noted above: the default devig was changed by hand after test-season
results had been seen, so the test seasons are not fully untouched for that one choice.

Tests in `tests/test_pricing.py` check that scrambling the closing odds changes no bet, and that
scrambling every test-season result, prediction and price changes no fitted value.
