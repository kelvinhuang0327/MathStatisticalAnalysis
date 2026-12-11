"""Anytime-valid sequential test of predictive skill with e-values (plan task B3).

A forward run is checked after every draw, and checking a fixed-sample p-value
again and again inflates false alarms. An e-process does not: under the null
hypothesis of no skill (each period wins with at most the tickets' exact
no-skill probability ``p_t``), the wealth of a fair bet

    E_t = prod_{s <= t} (1 + lam * (X_s - p_s)),   0 <= lam <= 1 / max p_s

has expectation at most 1 at every step, so by Ville's inequality
P(E_t >= 1 / alpha at any time) <= alpha. Stopping the first time the wealth
reaches 1 / alpha is therefore a valid level-alpha test however often it is
checked. Averaging the wealth of several bet sizes keeps that guarantee and
avoids having to guess the size of the skill in advance.
"""

from __future__ import annotations

import math
import random
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction

type Probability = float | Fraction

# Bet sizes as fractions of the largest allowed bet 1 / max p_t.
DEFAULT_BET_FRACTIONS: tuple[float, ...] = (0.025, 0.05, 0.1, 0.2, 0.4)


@dataclass(frozen=True, slots=True)
class SequentialResult:
    """Wealth path summary of the mixture e-process."""

    periods: int
    final_e_value: float
    max_e_value: float
    alpha: float
    rejected_at: int | None

    @property
    def rejected(self) -> bool:
        return self.rejected_at is not None


def _checked(outcomes: Sequence[bool], probabilities: Sequence[Probability]) -> list[float]:
    if len(outcomes) != len(probabilities):
        raise ValueError("outcomes and probabilities must have the same length")
    if any(type(outcome) is not bool for outcome in outcomes):
        raise ValueError("outcomes must be booleans")
    values = [float(p) for p in probabilities]
    if any(not 0.0 < p < 1.0 for p in values):
        raise ValueError("probabilities must lie strictly between 0 and 1")
    return values


def sequential_test(
    outcomes: Sequence[bool],
    probabilities: Sequence[Probability],
    alpha: float = 0.05,
    bet_fractions: Sequence[float] = DEFAULT_BET_FRACTIONS,
    max_probability: float | None = None,
) -> SequentialResult:
    """Run the mixture e-process over a replay or forward record, in order.

    ``max_probability`` caps the bet so it stays fixed in advance; it defaults
    to the largest probability in the record and must be at least that large.
    """
    values = _checked(outcomes, probabilities)
    if not 0 < alpha < 1:
        raise ValueError("alpha must be between 0 and 1")
    if not bet_fractions or any(not 0 < f <= 1 for f in bet_fractions):
        raise ValueError("bet fractions must lie in (0, 1]")
    ceiling = max(values, default=0.5) if max_probability is None else max_probability
    if values and ceiling < max(values):
        raise ValueError("max_probability must be at least every period's probability")
    bets = [fraction / ceiling for fraction in bet_fractions]
    log_wealth = [0.0] * len(bets)
    threshold = math.log(1 / alpha)
    max_e = 1.0
    rejected_at: int | None = None
    mixture = 1.0
    for index, (outcome, p) in enumerate(zip(outcomes, values, strict=True), start=1):
        excess = (1.0 if outcome else 0.0) - p
        for position, bet in enumerate(bets):
            log_wealth[position] += math.log1p(bet * excess)
        peak = max(log_wealth)
        mixture = math.exp(peak) * math.fsum(math.exp(w - peak) for w in log_wealth) / len(bets)
        max_e = max(max_e, mixture)
        if rejected_at is None and math.log(mixture) >= threshold:
            rejected_at = index
    return SequentialResult(
        periods=len(values),
        final_e_value=mixture,
        max_e_value=max_e,
        alpha=alpha,
        rejected_at=rejected_at,
    )


def simulate_rejection_rate(
    probability: float,
    true_probability: float,
    periods: int,
    runs: int,
    alpha: float = 0.05,
    seed: int = 0,
) -> float:
    """Share of simulated runs that reject at any time within ``periods``.

    With ``true_probability == probability`` this is the false-alarm rate
    (at most alpha by Ville's inequality); above it, it is the power.
    """
    if periods < 1 or runs < 1:
        raise ValueError("periods and runs must be positive")
    generator = random.Random(seed)
    probabilities = [probability] * periods
    rejections = 0
    for _ in range(runs):
        outcomes = [generator.random() < true_probability for _ in range(periods)]
        if sequential_test(outcomes, probabilities, alpha=alpha).rejected:
            rejections += 1
    return rejections / runs
