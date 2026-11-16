## Reading the results

- **The shots model is the weakest and is under-confident.** Its favourites win more often than it says
  (see the calibration plot). In practice the fitted proxy is driven almost entirely by shots on target,
  which squeezes the gap between strong and weak teams. It is a placeholder for xG, not a replacement.
- **Elo is as good as Dixon-Coles on goals.** Neither is close to the closing line; the gap is about
  3% of the closing line's RPS. Phase 3's blend with the sharp price is where accuracy should come from.
- **The benchmark is slightly easier after January 2026.** The market-average fallback scores worse
  than Pinnacle did, and multiplicative devigging leaves some favourite-longshot bias. Both effects
  flatter the models a little, never the benchmark, so the Pinnacle-only table is the stricter test.
- **Confidence intervals are a little too narrow.** The bootstrap treats matches as independent, but
  matches in the same round are correlated.

## Leakage audit

The `leakage-auditor` subagent reviewed the models, the walk-forward loop, the benchmark and the report
on 2026-11-16 and found **no leakage**. It confirmed that:

- every fit filters to `kickoff_utc < cutoff`, and the time-decay weights, shot-conversion rates,
  borrowed rho, new-team prior and Elo outcome map all come from that same pre-cutoff window;
- across all 33,702 prediction rows of the first full run, the training cutoff was at least 10 hours
  before kickoff;
- only team ids and kickoff times are read from the fixtures being predicted;
- closing odds are read only by `backtest/benchmark.py`, which only `backtest/report.py` imports;
- no match was dropped by the evaluation filters, so the comparison is not biased by selection.

Tests back this up: `tests/test_models_backtest.py` replaces every result and shot count at or after
the cutoff with junk and checks that the predictions do not change.
