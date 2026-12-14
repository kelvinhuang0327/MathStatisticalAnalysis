from __future__ import annotations

from fractions import Fraction
from math import comb

import pytest

from lottolab.research import forward_power_sample_size_r1 as fp


def _tail(n: int, c: int, p: Fraction) -> Fraction:
    return sum((comb(n, k) * p**k * (1 - p) ** (n - k) for k in range(c, n + 1)), Fraction(0))


def _suffix_tails(n: int, p: Fraction) -> list[Fraction]:
    """tails[c] = P(X >= c) for c = 0..n+1, exactly."""
    tails = [Fraction(0)] * (n + 2)
    for k in range(n, -1, -1):
        tails[k] = tails[k + 1] + comb(n, k) * p**k * (1 - p) ** (n - k)
    return tails


def _brute(p0: Fraction, p1: Fraction, alpha: Fraction, power: Fraction, limit: int):
    """Exact rational search: per n, smallest c with size <= alpha, then power."""
    rows: list[tuple[int, int, Fraction]] = []
    for n in range(1, limit + 1):
        tails0, tails1 = _suffix_tails(n, p0), _suffix_tails(n, p1)
        c = next(c for c in range(n + 2) if tails0[c] <= alpha)
        rows.append((n, c, tails1[c]))
    first = next(row for row in rows if row[2] >= power)
    last_below = max((n for n, _, pw in rows if pw < power), default=0)
    return first, last_below + 1


@pytest.mark.parametrize(
    ("p0", "p1"),
    [
        (Fraction(3, 10), Fraction(1, 2)),
        (Fraction(1, 10), Fraction(3, 10)),
        (Fraction(1, 2), Fraction(7, 10)),
        (Fraction(7, 10), Fraction(9, 10)),
    ],
)
def test_exact_search_matches_rational_brute_force(p0: Fraction, p1: Fraction) -> None:
    limit = 120
    (n, c, power), stable = _brute(p0, p1, Fraction(1, 20), Fraction(4, 5), limit)
    found = fp.exact_sample_size(float(p0), float(p1), scan_limit=limit)
    assert (found.n, found.critical, found.n_stable) == (n, c, stable)
    assert found.power == pytest.approx(float(power), abs=1e-12)
    assert found.size == pytest.approx(float(_tail(n, c, p0)), abs=1e-12)
    assert found.size <= fp.ALPHA


def test_known_textbook_case() -> None:
    found = fp.exact_sample_size(0.3, 0.5)
    assert (found.n, found.critical) == (39, 17)
    assert fp.normal_sample_size(0.3, 0.5) == 35


@pytest.mark.parametrize("n", [1, 7, 50, 333, 900])
def test_critical_count_and_power_agree_with_rational_tail(n: int) -> None:
    p0, p1 = Fraction(1, 8), Fraction(3, 16)
    c, size, power = fp.exact_power(n, float(p0), float(p1))
    assert _tail(n, c, p0) <= Fraction(1, 20) < _tail(n, c - 1, p0)
    assert size == pytest.approx(float(_tail(n, c, p0)), rel=1e-10, abs=1e-15)
    assert power == pytest.approx(float(_tail(n, c, p1)), rel=1e-10, abs=1e-15)


def test_running_scan_matches_direct_power_on_larger_n() -> None:
    p0, p1 = 0.031, 0.051
    found = fp.exact_sample_size(p0, p1)
    _, _, before = fp.exact_power(found.n - 1, p0, p1)
    c, _, at = fp.exact_power(found.n, p0, p1)
    assert c == found.critical
    assert at >= fp.TARGET_POWER
    # n_exact is the first crossing, so every smaller n falls short.
    assert all(fp.exact_power(n, p0, p1)[2] < fp.TARGET_POWER for n in range(1, found.n))
    assert before < fp.TARGET_POWER
    assert found.n_stable >= found.n
    assert all(
        fp.exact_power(n, p0, p1)[2] >= fp.TARGET_POWER
        for n in range(found.n_stable, found.n_stable + 40)
    )


def test_normal_sample_size_formula() -> None:
    # ((1.644854 * 0.5 + 0.841621 * sqrt(0.51 * 0.49)) / 0.01) ** 2 = 15454.3...
    assert fp.normal_sample_size(0.5, 0.51) == 15455
    assert fp.normal_sample_size(0.5, 0.52) < fp.normal_sample_size(0.5, 0.51)


def test_invalid_probabilities_rejected() -> None:
    with pytest.raises(ValueError, match="0 < p0 < p1 < 1"):
        fp.exact_sample_size(0.5, 0.4)
    with pytest.raises(ValueError, match="not reached"):
        fp.exact_sample_size(0.3, 0.31, scan_limit=50)


def test_check_result_flags_tampering() -> None:
    payload = {"alpha": 0.05, "rows": [1, 2, 3]}
    stored = {"payload": payload, "payload_sha256": fp._canonical_sha256(payload)}  # pyright: ignore[reportPrivateUsage]
    assert fp.check_result(stored, payload) == []
    assert fp.check_result(stored, {"alpha": 0.05, "rows": [1, 2, 4]}) == [
        "rows differs from a fresh recomputation"
    ]
    tampered = {"payload": {"alpha": 0.01, "rows": [1, 2, 3]}, "payload_sha256": "x"}
    assert "payload_sha256 does not match the payload" in fp.check_result(tampered, payload)
    assert fp.check_result({}, payload) == ["result has no payload"]


def test_upper_tail_edges() -> None:
    assert fp.binomial_upper_tail(10, 0, 0.3) == 1.0
    assert fp.binomial_upper_tail(10, 11, 0.3) == 0.0
    assert fp.binomial_pmf(5, -1, 0.3) == 0.0
    assert fp.binomial_upper_tail(10, 10, 0.3) == pytest.approx(0.3**10)
