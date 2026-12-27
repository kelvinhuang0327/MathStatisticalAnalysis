from __future__ import annotations

import json
from fractions import Fraction
from pathlib import Path
from typing import Any, cast

import pytest

from lottolab.application.layout_win_probability import (
    LOTTERIES,
    big_lotto_proven_optimum,
    layout_win_probability,
)
from lottolab.application.t539_searched_layouts_r4 import current_best_t539
from lottolab.research.other_lottery_bounds_r1 import POWER, T539


def test_proven_optima_match_the_best_known_layouts() -> None:
    proven_max = {"BIG_LOTTO": 10, "DAILY_539": 10, "POWER_LOTTO": 9}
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
        ("BIG_LOTTO", 11, Fraction(9116463, 28633528)),
        ("BIG_LOTTO", 12, Fraction(29468125, 85900584)),
        ("BIG_LOTTO", 34, Fraction(521_923_689, 601_304_088)),
    ],
)
def test_upper_bounds_come_from_the_certificates(
    lottery: str, ticket_count: int, ceiling: Fraction
) -> None:
    result = layout_win_probability(lottery, ticket_count)  # type: ignore[arg-type]
    assert result.ceiling_kind == "UPPER_BOUND"
    assert result.ceiling == ceiling


def test_best_known_never_exceeds_the_upper_bound() -> None:
    # Outside these ranges there is no certified ceiling to compare.
    counts = {"BIG_LOTTO": 34, "DAILY_539": 17, "POWER_LOTTO": 15}
    for lottery in LOTTERIES:
        for ticket_count in range(1, counts[lottery] + 1):
            result = layout_win_probability(lottery, ticket_count)
            if result.best_known is not None and result.ceiling is not None:
                assert result.best_known <= result.ceiling


def test_539_probability_and_gap_use_current_r4_layouts() -> None:
    for ticket_count in range(11, 19):
        current = current_best_t539(ticket_count)
        result = layout_win_probability("DAILY_539", ticket_count)
        assert current is not None
        assert result.best_known == current.probability
        assert result.best_known_source == current.source
        assert result.ceiling is not None and result.ceiling >= current.probability
        assert result.gap == result.ceiling - current.probability


@pytest.mark.parametrize(
    ("lottery", "ticket_count", "ceiling", "best", "kind"),
    [
        ("DAILY_539", 8, Fraction(432632, 575757), Fraction(432632, 575757), "PROVEN_OPTIMUM"),
        ("DAILY_539", 9, Fraction(150244, 191919), Fraction(150244, 191919), "PROVEN_OPTIMUM"),
        ("DAILY_539", 10, Fraction(156697, 191919), Fraction(156697, 191919), "PROVEN_OPTIMUM"),
        ("DAILY_539", 11, Fraction(488812, 575757), Fraction(488812, 575757), "PROVEN_OPTIMUM"),
        (
            "POWER_LOTTO",
            7,
            Fraction(1319525, 1840454),
            Fraction(1319525, 1840454),
            "PROVEN_OPTIMUM",
        ),
        ("POWER_LOTTO", 8, Fraction(725988, 920227), Fraction(725988, 920227), "PROVEN_OPTIMUM"),
        (
            "POWER_LOTTO",
            9,
            Fraction(1292633, 1577532),
            Fraction(1292633, 1577532),
            "PROVEN_OPTIMUM",
        ),
    ],
)
def test_certified_other_ceilings(
    lottery: str, ticket_count: int, ceiling: Fraction, best: Fraction, kind: str
) -> None:
    result = layout_win_probability(lottery, ticket_count)  # type: ignore[arg-type]
    assert (result.ceiling, result.best_known, result.ceiling_kind) == (ceiling, best, kind)
    assert result.gap == ceiling - best
    if kind == "PROVEN_OPTIMUM":
        assert result.gap == 0
    else:
        assert ceiling > best


def test_certified_ceilings_match_frozen_certificate_values() -> None:
    root = Path(__file__).resolve().parents[2] / "docs/research/matrix-native-results"

    def certificate(name: str) -> dict[str, Any]:
        return cast(dict[str, Any], json.loads((root / name).read_text(encoding="utf-8")))

    t539 = certificate("t539-k8-k10-exhaustive-optimum-r1.json")["payload"]["counts"]
    for count in (8, 10):
        assert layout_win_probability("DAILY_539", count).ceiling == Fraction(
            t539[str(count)]["optimum_probability"]
        )
    t539_k9 = certificate("t539-k9-exhaustive-optimum-r1.json")["payload"]
    assert layout_win_probability("DAILY_539", 9).ceiling == Fraction(
        t539_k9["optimum_probability"]
    )
    k11 = cast(
        dict[str, Any],
        json.loads(
            (root.parents[1] / "certificates/t539-k11-optimality.json").read_text(encoding="utf-8")
        ),
    )
    assert k11["result"] == "PROVEN_OPTIMUM"
    assert layout_win_probability("DAILY_539", 11).ceiling == Fraction(k11["optimum_probability"])
    power = certificate("p638-k7-k9-optimality-r1.json")
    for count in (7, 8):
        assert layout_win_probability("POWER_LOTTO", count).ceiling == Fraction(
            power[f"k{count}"]["optimum_probability"]
        )
    tree = certificate("p638-k9-tree-bound-r1.json")
    nine = certificate("p638-k9-degree-two-enumeration-r1.json")
    result = layout_win_probability("POWER_LOTTO", 9)
    assert result.ceiling == Fraction(nine["optimum"]["probability"])
    assert result.ceiling is not None
    assert result.ceiling <= Fraction(tree["bound"]["probability"])
    assert result.best_known == Fraction(tree["catalog"]["probability"])
    assert result.best_known == Fraction(power["k9"]["catalog_probability"])
    assert (T539.max_disjoint, POWER.max_disjoint) == (7, 6)


def test_counts_without_a_layout_or_a_bound_report_none() -> None:
    for ticket_count in (54, 55):
        result = layout_win_probability("BIG_LOTTO", ticket_count)
        assert (result.best_known is None) == (result.best_known_source is None)
        assert (result.ceiling is None) == (result.ceiling_kind is None)
        missing = result.best_known is None or result.ceiling is None
        assert (result.gap is None) == missing
    assert layout_win_probability("BIG_LOTTO", 55).best_known is None
    assert layout_win_probability("BIG_LOTTO", 54).ceiling is None

    for ticket_count in range(21, 26):
        for lottery in ("DAILY_539", "POWER_LOTTO"):
            available = layout_win_probability(lottery, ticket_count)
            assert available.best_known is not None
            assert available.best_known_source is not None
            if available.best_known == 1:
                assert available.ceiling == 1
                assert available.ceiling_kind == "PROVEN_OPTIMUM"
                assert available.gap == 0
            else:
                assert available.ceiling is None
                assert available.ceiling_kind is None
                assert available.gap is None

    neither = layout_win_probability("POWER_LOTTO", 100)
    assert (neither.best_known, neither.ceiling, neither.gap) == (None, None, None)


def test_539_k19_k20_keep_only_the_trivial_one_hundred_percent_bound() -> None:
    for ticket_count in (19, 20):
        result = layout_win_probability("DAILY_539", ticket_count)
        ceiling = result.ceiling
        assert ceiling is not None
        assert ceiling == Fraction(1)
        assert result.ceiling_kind == "UPPER_BOUND"
        assert result.best_known is not None and result.best_known < ceiling


def test_invalid_queries_are_rejected() -> None:
    with pytest.raises(ValueError, match="unsupported lottery"):
        layout_win_probability("KENO", 3)  # type: ignore[arg-type]
    for bad in (0, 101):
        with pytest.raises(ValueError, match=r"1\.\.100"):
            layout_win_probability("BIG_LOTTO", bad)


def test_known_one_hundred_percent_is_a_proven_optimum(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lottolab.application import layout_win_probability as probability_module

    def certain_layout(lottery: str, ticket_count: int) -> tuple[Fraction, str]:
        del lottery, ticket_count
        return Fraction(1), "synthetic"

    monkeypatch.setattr(probability_module, "_best_known", certain_layout)
    assert probability_module.layout_ceiling("BIG_LOTTO", 54) == (
        Fraction(1),
        "PROVEN_OPTIMUM",
    )
