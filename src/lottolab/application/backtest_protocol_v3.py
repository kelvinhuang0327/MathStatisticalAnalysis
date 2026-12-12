"""Backtest protocol v3 (plan task N6): what every reported result must carry.

* Primary measure: win probability, any official prize (Big Lotto counts 普獎).
  Expected prize money is a secondary column only and never orders a ranking.
* Two fixed evaluation periods, shown side by side for each strategy:
  ``FULL`` (the formal database's whole history) and ``FORWARD`` (lines written
  before each draw after the switch date; descriptive statistics only).
* Every result shows the random-ticket baseline, the exact expectation of the
  same tickets, and the minimum detectable gain for its number of periods.
"""

from __future__ import annotations

import math
from typing import Final

PROTOCOL_VERSION: Final = "backtest-protocol-v3"
EVALUATION_PERIODS: Final = ("FULL", "FORWARD")
PRIMARY_MEASURE: Final = "win_probability_any_prize"
SECONDARY_COLUMNS: Final = ("expected_prize",)
REQUIRED_COLUMNS: Final = ("baseline", "exact_expectation", "minimum_detectable_gain")
ALPHA_ONE_SIDED: Final = 0.05
POWER: Final = 0.80
Z_ALPHA: Final = 1.6448536269514722
Z_POWER: Final = 0.8416212335729143


def minimum_detectable_gain(probability: float, periods: int) -> float | None:
    """Smallest win-rate gain over ``probability`` that ``periods`` draws detect.

    One-sided 5% test with 80% power under the normal approximation:
    ``(z_0.95 + z_0.80) * sqrt(p (1 - p) / n)``.
    """
    if periods <= 0 or not 0.0 < probability < 1.0:
        return None
    return (Z_ALPHA + Z_POWER) * math.sqrt(probability * (1.0 - probability) / periods)


def periods_needed(probability: float, gain: float) -> int | None:
    """Draws needed before a true gain of ``gain`` is detectable at this protocol."""
    if gain <= 0 or not 0.0 < probability < 1.0:
        return None
    return math.ceil(((Z_ALPHA + Z_POWER) / gain) ** 2 * probability * (1.0 - probability))
