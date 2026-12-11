"""How much of an observed win rate is skill, and how sure can we be (plan task B1).

A replay records, for each period, whether the portfolio won and the exact
probability that the same tickets would win under a fair draw. Under the null
hypothesis of no predictive skill, the number of wins is a sum of independent
Bernoulli trials with those probabilities (a Poisson-binomial count). This
module turns that into:

* an exact (Clopper-Pearson) confidence interval for the win rate;
* the predictive gain (observed wins minus exact expectation) with its
  standard error and an exact one-sided p-value;
* empirical-Bayes shrinkage of predictive gains across many strategies, so a
  strategy that looks good on a short or lucky replay is pulled toward zero.

Pure standard library; nothing here reads the database or changes ranking.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from fractions import Fraction

from lottolab.application.replay_official_ranking import RankingPeriod

type Probability = float | Fraction


def _binomial_cdf(successes: int, trials: int, probability: float) -> float:
    """P(X <= successes) for X ~ Binomial(trials, probability)."""
    if successes < 0:
        return 0.0
    if successes >= trials:
        return 1.0
    if probability <= 0.0:
        return 1.0
    if probability >= 1.0:
        return 0.0
    log_p = math.log(probability)
    log_q = math.log1p(-probability)
    terms = [
        math.lgamma(trials + 1)
        - math.lgamma(k + 1)
        - math.lgamma(trials - k + 1)
        + k * log_p
        + (trials - k) * log_q
        for k in range(successes + 1)
    ]
    peak = max(terms)
    return min(1.0, math.exp(peak) * math.fsum(math.exp(term - peak) for term in terms))


def binomial_upper_tail(successes: int, trials: int, probability: float) -> float:
    """P(X >= successes) for X ~ Binomial(trials, probability)."""
    return max(0.0, 1.0 - _binomial_cdf(successes - 1, trials, probability))


def _solve_increasing(function: Callable[[float], float], target: float) -> float:
    """Bisection for p in [0, 1] where an increasing function crosses ``target``."""
    low, high = 0.0, 1.0
    for _ in range(200):
        middle = (low + high) / 2
        if function(middle) < target:
            low = middle
        else:
            high = middle
    return (low + high) / 2


def exact_binomial_interval(
    successes: int, trials: int, confidence: float = 0.95
) -> tuple[float, float]:
    """Two-sided Clopper-Pearson interval for a binomial win rate."""
    if type(successes) is not int or type(trials) is not int:
        raise ValueError("successes and trials must be integers")
    if trials < 1 or not 0 <= successes <= trials:
        raise ValueError("need 0 <= successes <= trials and trials >= 1")
    if not 0 < confidence < 1:
        raise ValueError("confidence must be between 0 and 1")
    tail = (1 - confidence) / 2
    lower = 0.0
    if successes > 0:
        # Smallest p with P(X >= successes) >= tail.
        lower = _solve_increasing(
            lambda p: 1.0 - _binomial_cdf(successes - 1, trials, p), tail
        )
    upper = 1.0
    if successes < trials:
        # Largest p with P(X <= successes) >= tail; the CDF falls as p rises.
        upper = _solve_increasing(lambda p: -_binomial_cdf(successes, trials, p), -tail)
    return lower, upper


def poisson_binomial_upper_tail(successes: int, probabilities: Sequence[Probability]) -> float:
    """P(X >= successes) for a sum of independent Bernoulli(p_i)."""
    distribution = [1.0]
    for raw in probabilities:
        p = float(raw)
        if not 0.0 <= p <= 1.0:
            raise ValueError("probabilities must lie in [0, 1]")
        nxt = [0.0] * (len(distribution) + 1)
        for count, mass in enumerate(distribution):
            nxt[count] += mass * (1.0 - p)
            nxt[count + 1] += mass * p
        distribution = nxt
    if successes <= 0:
        return 1.0
    if successes >= len(distribution):
        return 0.0
    return min(1.0, math.fsum(distribution[successes:]))


@dataclass(frozen=True, slots=True)
class PredictiveGain:
    """Observed wins against the exact no-skill expectation of the same tickets."""

    successes: int
    trials: int
    expected_successes: float
    variance: float
    p_value: float
    rate_interval: tuple[float, float]

    @property
    def observed_rate(self) -> float:
        return self.successes / self.trials

    @property
    def expected_rate(self) -> float:
        return self.expected_successes / self.trials

    @property
    def gain(self) -> float:
        """Win-rate gain over the exact expectation (fraction of periods)."""
        return (self.successes - self.expected_successes) / self.trials

    @property
    def standard_error(self) -> float:
        return math.sqrt(self.variance) / self.trials

    @property
    def z_score(self) -> float:
        if self.variance == 0:
            return 0.0
        return (self.successes - self.expected_successes) / math.sqrt(self.variance)


def predictive_gain(
    outcomes: Sequence[bool],
    exact_probabilities: Sequence[Probability],
    confidence: float = 0.95,
) -> PredictiveGain:
    """Test whether wins exceed what the tickets' layout alone predicts."""
    if len(outcomes) != len(exact_probabilities):
        raise ValueError("outcomes and probabilities must have the same length")
    if not outcomes:
        raise ValueError("need at least one evaluated period")
    if any(type(outcome) is not bool for outcome in outcomes):
        raise ValueError("outcomes must be booleans")
    probabilities = [float(p) for p in exact_probabilities]
    successes = sum(outcomes)
    return PredictiveGain(
        successes=successes,
        trials=len(outcomes),
        expected_successes=math.fsum(probabilities),
        variance=math.fsum(p * (1.0 - p) for p in probabilities),
        p_value=poisson_binomial_upper_tail(successes, probabilities),
        rate_interval=exact_binomial_interval(successes, len(outcomes), confidence),
    )


@dataclass(frozen=True, slots=True)
class ShrunkGain:
    """One strategy's predictive gain before and after shrinkage."""

    name: str
    raw_gain: float
    standard_error: float
    shrinkage_factor: float

    @property
    def shrunk_gain(self) -> float:
        return self.raw_gain * self.shrinkage_factor


def shrink_predictive_gains(gains: Sequence[tuple[str, PredictiveGain]]) -> tuple[ShrunkGain, ...]:
    """Normal-normal empirical Bayes toward zero gain (DerSimonian-Laird tau²).

    The prior centre is zero because, under a fair draw, no strategy can have
    predictive skill; tau² measures how much real spread the data support.
    Each gain keeps ``tau² / (tau² + se²)`` of its size, so a gain measured on
    a short replay is pulled toward zero more than one measured on a long one.
    """
    if not gains:
        return ()
    estimates = [item.gain for _, item in gains]
    variances = [item.standard_error**2 for _, item in gains]
    usable = [(e, v) for e, v in zip(estimates, variances, strict=True) if v > 0]
    tau_squared = 0.0
    if usable:
        # Prior mean fixed at zero: E[sum w*e^2] = k + tau^2 * sum w, with w = 1/se^2.
        weights = [1.0 / v for _, v in usable]
        q_statistic = math.fsum(w * e * e for w, (e, _) in zip(weights, usable, strict=True))
        tau_squared = max(0.0, (q_statistic - len(usable)) / math.fsum(weights))
    results: list[ShrunkGain] = []
    for (name, item), variance in zip(gains, variances, strict=True):
        if variance == 0:
            factor = 1.0
        elif tau_squared == 0:
            factor = 0.0
        else:
            factor = tau_squared / (tau_squared + variance)
        results.append(
            ShrunkGain(
                name=name,
                raw_gain=item.gain,
                standard_error=item.standard_error,
                shrinkage_factor=factor,
            )
        )
    return tuple(results)


def predictive_gain_from_periods(
    periods: Sequence[RankingPeriod], confidence: float = 0.95
) -> PredictiveGain | None:
    """Predictive gain of a replay cohort; ``None`` unless every period is scorable.

    Every period must be EVALUATED with a recorded exact expectation, because a
    gap in the cohort would make the comparison with the expectation biased.
    """
    if not periods:
        return None
    outcomes: list[bool] = []
    probabilities: list[Fraction] = []
    for period in periods:
        if (
            period.status != "EVALUATED"
            or period.success is None
            or period.exact_expectation is None
        ):
            return None
        outcomes.append(period.success)
        probabilities.append(period.exact_expectation)
    return predictive_gain(outcomes, probabilities, confidence)
