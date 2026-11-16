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
  - The best price is taken over far more books than our nine.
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
