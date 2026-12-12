from __future__ import annotations

from fractions import Fraction

import pytest

from lottolab.application.layout_win_probability import (
    LOTTERIES,
    big_lotto_proven_optimum,
    layout_win_probability,
)


def test_proven_optima_match_the_best_known_layouts() -> None:
    proven_max = {"BIG_LOTTO": 10, "DAILY_539": 7, "POWER_LOTTO": 6}
    for lottery in LOTTERIES:
        for ticket_count in range(1, proven_max[lottery] + 1):
            result = layout_win_probability(lottery, ticket_count)
            assert result.ceiling_kind == "PROVEN_OPTIMUM"
            assert result.best_known == result.ceiling
            assert result.gap == 0


def test_big_lotto_optima_are_the_certified_outcome_counts() -> None:
    total = 601_304_088
    assert big_lotto_proven_optimum(1) == Fraction(18_611_432, total)
    assert big_lotto_proven_optimum(8) == Fraction(145_873_056, total)
    assert big_lotto_proven_optimum(9) == Fraction(161_337_120, total)
    assert big_lotto_proven_optimum(10) == Fraction(176_345_645, total)
    with pytest.raises(ValueError, match=r"1\.\.10"):
        big_lotto_proven_optimum(11)


@pytest.mark.parametrize(
    ("lottery", "ticket_count", "ceiling"),
    [
        ("BIG_LOTTO", 11, Fraction(839067, 2603048)),
        ("BIG_LOTTO", 12, Fraction(35220589, 100217348)),
        ("BIG_LOTTO", 34, Fraction(596724805, 601304088)),
        ("DAILY_539", 8, Fraction(444844, 575757)),
        ("DAILY_539", 10, Fraction(551155, 575757)),
        ("POWER_LOTTO", 7, Fraction(8163101, 11042724)),
        ("POWER_LOTTO", 9, Fraction(5875, 6216)),
    ],
)
def test_upper_bounds_come_from_the_chained_certificates(
    lottery: str, ticket_count: int, ceiling: Fraction
) -> None:
    result = layout_win_probability(lottery, ticket_count)  # type: ignore[arg-type]
    assert result.ceiling_kind == "UPPER_BOUND"
    assert result.ceiling == ceiling


def test_best_known_never_exceeds_the_upper_bound() -> None:
    bounded = {"BIG_LOTTO": range(11, 26), "DAILY_539": range(8, 11), "POWER_LOTTO": range(7, 10)}
    for lottery, ticket_counts in bounded.items():
        for ticket_count in ticket_counts:
            result = layout_win_probability(lottery, ticket_count)  # type: ignore[arg-type]
            assert result.best_known is not None
            assert result.gap is not None
            assert result.gap > 0


def test_counts_without_a_layout_or_a_bound_report_none() -> None:
    for ticket_count in (34, 54, 55):
        result = layout_win_probability("BIG_LOTTO", ticket_count)
        assert (result.best_known is None) == (result.best_known_source is None)
        assert (result.ceiling is None) == (result.ceiling_kind is None)
        missing = result.best_known is None or result.ceiling is None
        assert (result.gap is None) == missing
    assert layout_win_probability("BIG_LOTTO", 55).best_known is None
    assert layout_win_probability("BIG_LOTTO", 54).ceiling is None

    no_bound = layout_win_probability("DAILY_539", 11)
    assert no_bound.best_known is not None
    assert no_bound.ceiling is None
    assert no_bound.ceiling_kind is None
    assert no_bound.gap is None

    neither = layout_win_probability("POWER_LOTTO", 100)
    assert (neither.best_known, neither.ceiling, neither.gap) == (None, None, None)


def test_invalid_queries_are_rejected() -> None:
    with pytest.raises(ValueError, match="unsupported lottery"):
        layout_win_probability("KENO", 3)  # type: ignore[arg-type]
    for bad in (0, 101):
        with pytest.raises(ValueError, match=r"1\.\.100"):
            layout_win_probability("BIG_LOTTO", bad)
