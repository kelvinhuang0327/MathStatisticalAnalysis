from __future__ import annotations

from collections.abc import Iterator
from fractions import Fraction
from math import comb
from types import SimpleNamespace
from typing import cast

import pytest

from lottolab.application import replay_official_ranking as ranking
from lottolab.application.geometry_class_probability import (
    geometry_class_composition_count,
    geometry_class_expectations,
)
from lottolab.application.historical_success_random_baseline import (
    official_any_prize_probability,
)


def _disjoint_eight_ticket_formula() -> tuple[Fraction, Fraction]:
    """Manually sum the bounded class compositions for eight disjoint tickets."""
    main_draws = comb(49, 6)
    m3_plus_count = 0
    rescued_special_count = 0

    def allocations(
        ticket_index: int, remaining: int, hits: tuple[int, ...]
    ) -> Iterator[tuple[tuple[int, ...], int]]:
        if ticket_index == 8:
            if remaining <= 1:
                yield hits, remaining
            return
        for ticket_hits in range(min(6, remaining) + 1):
            yield from allocations(
                ticket_index + 1,
                remaining - ticket_hits,
                (*hits, ticket_hits),
            )

    for hits, unused_numbers in allocations(0, 6, ()):
        weight = comb(1, unused_numbers)
        for ticket_hits in hits:
            weight *= comb(6, ticket_hits)
        if any(ticket_hits >= 3 for ticket_hits in hits):
            m3_plus_count += weight
        else:
            rescued_special_count += weight * sum(
                6 - ticket_hits for ticket_hits in hits if ticket_hits == 2
            )
    return (
        Fraction(m3_plus_count, main_draws),
        Fraction(m3_plus_count * 43 + rescued_special_count, main_draws * 43),
    )


def test_one_ticket_matches_independent_official_exact_probability() -> None:
    assert geometry_class_expectations(((0, 43), (1, 6)), 1) == (
        Fraction(4654, 249711),
        official_any_prize_probability(1).as_fraction(),
    )


def test_eight_disjoint_tickets_match_hand_combinatorial_formula() -> None:
    key = ((0, 1), *((1 << index, 6) for index in range(8)))
    assert geometry_class_expectations(key, 8) == _disjoint_eight_ticket_formula()


def test_composition_count_matches_known_small_geometries() -> None:
    assert geometry_class_composition_count(((0, 43), (1, 6)), 1) == 7
    disjoint_key = ((0, 1), *((1 << i, 6) for i in range(8)))
    assert geometry_class_composition_count(disjoint_key, 8) == 2508


@pytest.mark.parametrize(
    ("key", "ticket_count"),
    [
        ((), 1),
        (((0, 43), (1, 6)), 0),
        (((0, 42), (1, 6)), 1),
        (((0, 43), (2, 6)), 1),
        (((1, 6), (0, 43)), 1),
        (((0, 43), (1, 6), (1, 1)), 1),
    ],
)
def test_invalid_geometry_is_rejected(key: tuple[tuple[int, int], ...], ticket_count: int) -> None:
    with pytest.raises(ValueError):
        geometry_class_expectations(key, ticket_count)


def test_replay_uses_class_kernel_at_the_routing_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = ((0, 43), (1, 6))
    expected = (Fraction(4654, 249711), Fraction(7729, 249711))
    def composition_at_ceiling(
        _key: tuple[tuple[int, int], ...], _ticket_count: int
    ) -> int:
        return ranking.GEOMETRY_CLASS_COMPOSITION_MAX

    def expected_at_ceiling(
        _key: tuple[tuple[int, int], ...], _ticket_count: int
    ) -> tuple[Fraction, Fraction]:
        return expected

    monkeypatch.setattr(ranking, "geometry_class_composition_count", composition_at_ceiling)
    monkeypatch.setattr(ranking, "geometry_class_expectations", expected_at_ceiling)

    def unexpected_evaluation(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("small class spaces must use the grouped kernel")

    monkeypatch.setattr(ranking, "evaluate_portfolio", unexpected_evaluation)
    result = ranking.compute_geometry_expectations(key, 1)
    assert (result.rule_o, result.current) == expected


def test_replay_keeps_complete_draw_fallback_above_the_routing_ceiling(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = ((0, 43), (1, 6))
    expected = SimpleNamespace(
        m3_plus=Fraction(4654, 249711),
        official_any_prize=Fraction(7729, 249711),
    )
    def composition_above_ceiling(
        _key: tuple[tuple[int, int], ...], _ticket_count: int
    ) -> int:
        return ranking.GEOMETRY_CLASS_COMPOSITION_MAX + 1

    def placeholder_draws() -> ranking.DrawMasks:
        return cast(ranking.DrawMasks, object())

    def fallback_evaluation(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return expected

    monkeypatch.setattr(ranking, "geometry_class_composition_count", composition_above_ceiling)
    monkeypatch.setattr(ranking, "ranking_draws", placeholder_draws)
    monkeypatch.setattr(ranking, "evaluate_portfolio", fallback_evaluation)

    result = ranking.compute_geometry_expectations(key, 1)
    assert (result.rule_o, result.current) == (
        expected.m3_plus,
        expected.official_any_prize,
    )
