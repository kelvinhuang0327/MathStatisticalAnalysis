"""Forward draws needed to show a real win-rate gain over a layout's exact expectation.

For each lottery and ticket count K = 1..10 the null win probability p0 is the exact
probability that the repository's current best-known layout wins any prize in one draw
(Big Lotto includes 普獎; a draw counts as a win when at least one ticket wins). The
question is: how many forward (live) draws must be logged before an exact one-sided
binomial test at alpha = 0.05 has 80% power to detect a true rate of p0 + 1 pp or
p0 + 2 pp?

Test: reject H0 (rate = p0) after n draws when the win count X >= c, where c is the
smallest count with P(X >= c | p0) <= alpha. Power is P(X >= c | p0 + gain). Because
X is discrete the power curve is a sawtooth in n, so two sample sizes are reported:

* ``n_exact``: the smallest n whose exact test reaches 80% power;
* ``n_exact_stable``: the smallest n from which every larger n, through the scan
  limit, also reaches 80% power.

The normal-approximation size ``ceil(((z_a sqrt(p0 q0) + z_b sqrt(p1 q1)) / gain)^2)``
is shown beside them. Draw counts convert to calendar time with the regular weekly
schedule (Big Lotto Tue/Fri, Power Lotto Mon/Thu, 539 Mon-Sat). Nothing here reads
draw history; the cadence figures observed in the draw database are recorded as
constants for reference only.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from statistics import NormalDist
from typing import Any, Final

REPO_ROOT: Final = Path(__file__).resolve().parents[3]
RESULT_PATH: Final = REPO_ROOT / "docs/research/forward-power-sample-size-r1.json"
CHECK_COMMAND: Final = (
    "PYTHONPATH=src python -m lottolab.research.forward_power_sample_size_r1 --check"
)

ALPHA: Final = 0.05
TARGET_POWER: Final = 0.80
GAINS: Final[tuple[Fraction, ...]] = (Fraction(1, 100), Fraction(2, 100))
TICKET_COUNTS: Final = tuple(range(1, 11))
LOTTERIES: Final = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
WEEKS_PER_YEAR: Final = 365.25 / 7
# Values within this distance of the alpha or power threshold are re-decided with a
# direct tail sum instead of the running update.
_BORDER: Final = 1e-9

# Regular weekly schedule used for the calendar conversion.
DRAWS_PER_WEEK: Final[dict[str, int]] = {"BIG_LOTTO": 2, "DAILY_539": 6, "POWER_LOTTO": 2}
# Read-only observation of the draw database (draws dated 2025-01-01 .. 2026-12-08),
# kept for reference. Big Lotto runs above 2/week because of extra holiday draws on
# days other than Tue/Fri; 539 and Power Lotto follow their schedules.
OBSERVED_CADENCE: Final[dict[str, dict[str, Any]]] = {
    "BIG_LOTTO": {
        "regular_days": "Tue, Fri",
        "draws": 230,
        "first": "2025-01-03",
        "last": "2026-12-08",
        "draws_per_week": 2.284,
    },
    "DAILY_539": {
        "regular_days": "Mon-Sat",
        "draws": 612,
        "first": "2025-01-01",
        "last": "2026-12-08",
        "draws_per_week": 6.059,
    },
    "POWER_LOTTO": {
        "regular_days": "Mon, Thu",
        "draws": 202,
        "first": "2025-01-02",
        "last": "2026-12-07",
        "draws_per_week": 2.006,
    },
}


@dataclass(frozen=True, slots=True)
class ExactSampleSize:
    """Result of the exact one-sided binomial sample-size search."""

    n: int
    critical: int
    size: float
    power: float
    n_stable: int
    scan_limit: int


def _log_pmf(n: int, k: int, log_p: float, log_q: float) -> float:
    log_choose = math.lgamma(n + 1) - math.lgamma(k + 1) - math.lgamma(n - k + 1)
    return log_choose + k * log_p + (n - k) * log_q


def binomial_pmf(n: int, k: int, p: float) -> float:
    """P(X = k) for X ~ Binomial(n, p) with 0 < p < 1; zero outside 0..n."""
    if k < 0 or k > n:
        return 0.0
    return math.exp(_log_pmf(n, k, math.log(p), math.log1p(-p)))


def binomial_upper_tail(n: int, c: int, p: float) -> float:
    """P(X >= c) for X ~ Binomial(n, p), summed term by term."""
    if c <= 0:
        return 1.0
    if c > n:
        return 0.0
    log_p, log_q = math.log(p), math.log1p(-p)
    mean = n * p
    terms: list[float] = []
    total = 0.0
    for k in range(c, n + 1):
        term = math.exp(_log_pmf(n, k, log_p, log_q))
        terms.append(term)
        total += term
        if k > mean and term <= 1e-18 * total:
            break
    return min(1.0, math.fsum(terms))


def critical_count(n: int, p0: float, alpha: float = ALPHA) -> int:
    """Smallest c with P(X >= c | n, p0) <= alpha (direct computation)."""
    c = max(0, math.floor(n * p0))
    while binomial_upper_tail(n, c, p0) > alpha:
        c += 1
    while c > 0 and binomial_upper_tail(n, c - 1, p0) <= alpha:
        c -= 1
    return c


def exact_power(n: int, p0: float, p1: float, alpha: float = ALPHA) -> tuple[int, float, float]:
    """Critical count, exact size and exact power of the level-alpha test after n draws."""
    c = critical_count(n, p0, alpha)
    return c, binomial_upper_tail(n, c, p0), binomial_upper_tail(n, c, p1)


def exact_sample_size(
    p0: float,
    p1: float,
    *,
    alpha: float = ALPHA,
    power: float = TARGET_POWER,
    scan_limit: int | None = None,
) -> ExactSampleSize:
    """Smallest n whose exact one-sided binomial test reaches ``power`` at p1.

    The scan walks n upward keeping P(X >= c) under p0 and p1 current with
    P_n(X >= c) = P_{n-1}(X >= c) + p P_{n-1}(X = c - 1); any step whose size or power
    lies within 1e-9 of its threshold is re-decided by a direct tail sum.
    """
    if not 0 < p0 < p1 < 1:
        raise ValueError("need 0 < p0 < p1 < 1")
    limit = scan_limit if scan_limit is not None else 2 * normal_sample_size(p0, p1) + 1000
    lp0, lq0, lp1, lq1 = math.log(p0), math.log1p(-p0), math.log(p1), math.log1p(-p1)

    def pmf0(n: int, k: int) -> float:
        return math.exp(_log_pmf(n, k, lp0, lq0)) if 0 <= k <= n else 0.0

    def pmf1(n: int, k: int) -> float:
        return math.exp(_log_pmf(n, k, lp1, lq1)) if 0 <= k <= n else 0.0

    # n = 0: X = 0, so P(X >= 1) = 0 <= alpha and c = 1.
    c, s0, s1 = 1, 0.0, 0.0
    first: tuple[int, int, float, float] | None = None
    last_below = 0
    for n in range(1, limit + 1):
        s0 += p0 * pmf0(n - 1, c - 1)
        s1 += p1 * pmf1(n - 1, c - 1)
        while s0 > alpha + _BORDER:
            s0 -= pmf0(n, c)
            s1 -= pmf1(n, c)
            c += 1
        if abs(s0 - alpha) <= _BORDER or abs(s1 - power) <= _BORDER:
            c, s0, s1 = exact_power(n, p0, p1, alpha)
        if s1 >= power:
            if first is None:
                first = (n, c, s0, s1)
        else:
            last_below = n
    if first is None or last_below >= limit:
        raise ValueError(f"power {power} not reached by n = {limit}")
    n_first, c_first, _, _ = first
    c_check, size, achieved = exact_power(n_first, p0, p1, alpha)
    if c_check != c_first or achieved < power:
        raise ArithmeticError(f"running update disagrees with direct sum at n = {n_first}")
    return ExactSampleSize(n_first, c_first, size, achieved, last_below + 1, limit)


def normal_sample_size(
    p0: float, p1: float, *, alpha: float = ALPHA, power: float = TARGET_POWER
) -> int:
    """Normal-approximation n for the one-sided one-sample proportion test."""
    z_a = NormalDist().inv_cdf(1 - alpha)
    z_b = NormalDist().inv_cdf(power)
    root = z_a * math.sqrt(p0 * (1 - p0)) + z_b * math.sqrt(p1 * (1 - p1))
    return math.ceil((root / (p1 - p0)) ** 2)


def best_known_probability(lottery: str, ticket_count: int) -> tuple[Fraction, str]:
    """Exact any-prize win probability of the current best-known layout."""
    from lottolab.application.layout_win_probability import layout_win_probability

    result = layout_win_probability(lottery, ticket_count)  # pyright: ignore[reportArgumentType]
    if result.best_known is None or result.best_known_source is None:
        raise ValueError(f"no best-known layout for {lottery} K={ticket_count}")
    return result.best_known, result.best_known_source


def _row(lottery: str, ticket_count: int) -> dict[str, Any]:
    p0, source = best_known_probability(lottery, ticket_count)
    per_week = DRAWS_PER_WEEK[lottery]
    gains: list[dict[str, Any]] = []
    for gain in GAINS:
        p1 = p0 + gain
        exact = exact_sample_size(float(p0), float(p1))
        normal = normal_sample_size(float(p0), float(p1))
        weeks = exact.n / per_week
        gains.append(
            {
                "gain_pp": int(gain * 100),
                "p1": round(float(p1), 6),
                "n_exact": exact.n,
                "critical_wins": exact.critical,
                "critical_win_rate": round(exact.critical / exact.n, 6),
                "exact_size": round(exact.size, 6),
                "exact_power": round(exact.power, 6),
                "n_exact_stable": exact.n_stable,
                "stable_checked_through": exact.scan_limit,
                "n_normal": normal,
                "weeks": round(weeks, 1),
                "years": round(weeks / WEEKS_PER_YEAR, 2),
                "years_stable": round(exact.n_stable / per_week / WEEKS_PER_YEAR, 2),
            }
        )
    return {
        "ticket_count": ticket_count,
        "p0": f"{p0.numerator}/{p0.denominator}",
        "p0_decimal": round(float(p0), 6),
        "p0_source": source,
        "gains": gains,
    }


def result_payload() -> dict[str, Any]:
    return {
        "task_id": "C3_FORWARD_POWER_SAMPLE_SIZE_R1",
        "event": "ANY_OFFICIAL_PRIZE_AT_LEAST_ONE_TICKET",
        "test": "exact one-sided binomial, reject when wins >= critical_wins",
        "alpha": ALPHA,
        "target_power": TARGET_POWER,
        "gains_pp": [int(g * 100) for g in GAINS],
        "draws_per_week": DRAWS_PER_WEEK,
        "observed_cadence": OBSERVED_CADENCE,
        "weeks_per_year": round(WEEKS_PER_YEAR, 4),
        "lotteries": {lottery: [_row(lottery, k) for k in TICKET_COUNTS] for lottery in LOTTERIES},
        "check_command": CHECK_COMMAND,
    }


def _canonical_sha256(payload: dict[str, Any]) -> str:
    text = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(text.encode()).hexdigest()


def build_result() -> dict[str, Any]:
    payload = result_payload()
    return {"payload": payload, "payload_sha256": _canonical_sha256(payload)}


def check_result(stored: dict[str, Any], fresh: dict[str, Any]) -> list[str]:
    """Differences between a stored result and a fresh payload (empty means it checks)."""
    payload = stored.get("payload")
    if not isinstance(payload, dict):
        return ["result has no payload"]
    problems: list[str] = []
    if stored.get("payload_sha256") != _canonical_sha256(payload):  # pyright: ignore[reportUnknownArgumentType]
        problems.append("payload_sha256 does not match the payload")
    for key, value in fresh.items():
        if payload.get(key) != value:  # pyright: ignore[reportUnknownMemberType]
            problems.append(f"{key} differs from a fresh recomputation")
    return problems


def format_table(payload: dict[str, Any]) -> str:
    lines = ["lottery      K  p0        gain  n_exact  n_stable  n_normal  crit  weeks    years"]
    for lottery, rows in payload["lotteries"].items():
        for row in rows:
            for g in row["gains"]:
                lines.append(
                    f"{lottery:<11} {row['ticket_count']:>2}  {row['p0_decimal']:.6f}  "
                    f"+{g['gain_pp']}pp  {g['n_exact']:>7}  {g['n_exact_stable']:>8}  "
                    f"{g['n_normal']:>8}  {g['critical_wins']:>4}  {g['weeks']:>7}  "
                    f"{g['years']:>6}"
                )
    return "\n".join(lines)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0] if __doc__ else None)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--check", action="store_true", help="recompute and compare")
    group.add_argument("--write", action="store_true", help="write the result file")
    args = parser.parse_args(argv)
    built = build_result()
    if args.write:
        text = json.dumps(built, indent=2, ensure_ascii=False) + "\n"
        RESULT_PATH.write_text(text, encoding="utf-8")
        print(f"wrote {RESULT_PATH.relative_to(REPO_ROOT)}")
        return 0
    print(format_table(built["payload"]))
    if not args.check:
        return 0
    stored = json.loads(RESULT_PATH.read_text(encoding="utf-8"))
    problems = check_result(stored, built["payload"])
    for problem in problems:
        print(f"FAIL: {problem}", file=sys.stderr)
    print("OK" if not problems else "FAILED")
    return 0 if not problems else 1


if __name__ == "__main__":
    raise SystemExit(main())
