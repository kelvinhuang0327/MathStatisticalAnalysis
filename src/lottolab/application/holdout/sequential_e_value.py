"""Shadow sequential e-value for the holdout promotion check (plan task P8).

The decision rule stays the frozen 100-draw p-value test. This module only
adds a number to the report: an anytime-valid e-value that could be looked at
after every draw without inflating the false-alarm rate.

Null hypothesis: in draw ``i`` the portfolio wins any official prize with its
exact probability ``p_i`` (a fair draw, no skill). For a fixed bet ``c`` in
(0, 1] the per-draw factor is

* ``1 + c * (1 - p_i) / p_i`` after a win,
* ``1 - c`` after a loss,

whose expectation under the null is exactly 1, so the running product is a
nonnegative martingale. Averaging the products for a fixed grid of bets is
again a martingale. By Ville's inequality the chance that it ever reaches
``1 / alpha`` under the null is at most ``alpha``.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from typing import Final

SHADOW_LABEL: Final = "影子,不影響決策"
SHADOW_ALPHA: Final = Fraction(1, 20)
BETS: Final = (
    Fraction(1, 20),
    Fraction(1, 10),
    Fraction(1, 5),
    Fraction(3, 10),
    Fraction(1, 2),
)


@dataclass(frozen=True, slots=True)
class SequentialEValue:
    e_value: Fraction
    running_max: Fraction
    threshold: Fraction
    draws: int

    @property
    def would_reject(self) -> bool:
        """Whether the e-process ever reached 1/alpha (shadow only)."""
        return self.running_max >= self.threshold


def sequential_e_value(
    probabilities: Sequence[Fraction],
    outcomes: Sequence[bool],
    *,
    bets: Sequence[Fraction] = BETS,
    alpha: Fraction = SHADOW_ALPHA,
) -> SequentialEValue:
    """Mixture betting e-process over the draws in order."""
    if len(probabilities) != len(outcomes):
        raise ValueError("probabilities and outcomes must have the same length")
    if not bets or any(not 0 < bet <= 1 for bet in bets):
        raise ValueError("bets must be in (0, 1]")
    if not 0 < alpha < 1:
        raise ValueError("alpha must be in (0, 1)")
    wealth = [Fraction(1)] * len(bets)
    running_max = Fraction(1)
    for probability, won in zip(probabilities, outcomes, strict=True):
        if not 0 < probability < 1:
            raise ValueError("probabilities must be in (0, 1)")
        for index, bet in enumerate(bets):
            factor = 1 + bet * (1 - probability) / probability if won else 1 - bet
            wealth[index] *= factor
        running_max = max(running_max, sum(wealth, Fraction(0)) / len(bets))
    return SequentialEValue(
        e_value=sum(wealth, Fraction(0)) / len(bets),
        running_max=running_max,
        threshold=1 / alpha,
        draws=len(outcomes),
    )


def shadow_report(probabilities: Sequence[Fraction], outcomes: Sequence[bool]) -> dict[str, object]:
    """JSON-ready shadow block for the promotion record."""
    result = sequential_e_value(probabilities, outcomes)
    return {
        "label": SHADOW_LABEL,
        "affects_decision": False,
        "method": "mixture betting e-process, bets 0.05-0.5, Ville bound",
        "draws": result.draws,
        "e_value": float(result.e_value),
        "running_max": float(result.running_max),
        "threshold": float(result.threshold),
        "would_reject": result.would_reject,
    }
