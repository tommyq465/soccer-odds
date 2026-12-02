"""What a bet costs: the expected cost of a $100 stake at a book's price, measured against our
fair probability. Deterministic; read by the website (no model stack, no network).

cost per $100 = -(p_fair * decimal - 1) * 100 = -edge * 100

A positive number is the average amount a $100 bet loses at that price if our fair probability
is right; a negative one is an expected gain (a price above our fair odds, i.e. a value bet).
The bookmaker's margin (overround) is how far the three implied probabilities add up past 100%.
"""

from __future__ import annotations

import math

STAKE = 100.0


def cost_per_100(p_fair: float, decimal: float) -> float | None:
    """Expected cost of a $100 bet at ``decimal`` odds when the outcome's fair probability is
    ``p_fair``; negative = an expected gain. None when either input is missing or invalid."""
    if p_fair is None or decimal is None:
        return None
    p, d = float(p_fair), float(decimal)
    if not (math.isfinite(p) and math.isfinite(d)) or not 0 < p < 1 or d <= 1:
        return None
    return -(p * d - 1.0) * STAKE


def margin(home: float, draw: float, away: float) -> float | None:
    """The book's margin on a 1X2 market: sum of implied probabilities - 1 (0.05 = 5%)."""
    try:
        h, d, a = float(home), float(draw), float(away)
    except (TypeError, ValueError):
        return None
    if not all(math.isfinite(x) and x > 1 for x in (h, d, a)):
        return None
    return 1 / h + 1 / d + 1 / a - 1
