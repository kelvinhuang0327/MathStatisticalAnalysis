"""Exact pins for the best-known Big Lotto layout catalog (plan task A2)."""

from __future__ import annotations

import random
from fractions import Fraction

import pytest

from lottolab.application.biglotto_best_layout import remap_onto_layout
from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    OFFICIAL_RANKED_PRIZE,
    WIN_DEFINITIONS,
    best_known_layout,
    disjoint_layout,
    exact_win_probability,
    random_win_probability,
    remap_to_best_known_layout,
    supported_ticket_counts,
)
from lottolab.application.replay_official_ranking import portfolio_geometry_key

# (source, exact probability) per ticket count for (RANKED, ANY). Ranked uses the
# formal ranking event (普獎 excluded); ANY includes 普獎.
EXPECTED_BEST_KNOWN: dict[int, tuple[tuple[str, Fraction], tuple[str, Fraction]]] = {
    1: (
        ("disjoint", Fraction(3629, 249711)),
        ("disjoint", Fraction(7729, 249711)),
    ),
    2: (
        ("disjoint", Fraction(2184433, 75163011)),
        ("disjoint", Fraction(220923, 3579191)),
    ),
    3: (
        ("disjoint", Fraction(1092104, 25054337)),
        ("disjoint", Fraction(330422, 3579191)),
    ),
    4: (
        ("disjoint", Fraction(4367966, 75163011)),
        ("disjoint", Fraction(1317838, 10737573)),
    ),
    5: (
        ("disjoint", Fraction(237365, 3267957)),
        ("disjoint", Fraction(547495, 3579191)),
    ),
    6: (
        ("disjoint", Fraction(198503, 2277667)),
        ("disjoint", Fraction(655069, 3579191)),
    ),
    7: (
        ("disjoint", Fraction(1091654, 10737573)),
        ("disjoint", Fraction(326572, 1533939)),
    ),
    8: (
        ("disjoint", Fraction(1247476, 10737573)),
        ("disjoint", Fraction(868292, 3579191)),
    ),
    9: (
        ("biglotto_best_layout", Fraction(9765058, 75163011)),
        ("biglotto_best_layout", Fraction(960340, 3579191)),
    ),
    10: (
        ("sealed_geometry", Fraction(3595400, 25054337)),
        ("sealed_geometry", Fraction(536005, 1827672)),
    ),
    11: (
        ("biglotto_best_layout", Fraction(11806757, 75163011)),
        ("biglotto_best_layout", Fraction(580841, 1827672)),
    ),
    12: (
        ("biglotto_best_layout", Fraction(12827341, 75163011)),
        ("biglotto_best_layout", Fraction(2100685, 6135756)),
    ),
    13: (
        ("biglotto_best_layout", Fraction(659416, 3579191)),
        ("biglotto_best_layout", Fraction(2864279, 7809144)),
    ),
    20: (
        ("sealed_geometry", Fraction(987573, 3579191)),
        ("sealed_geometry", Fraction(1864666, 3579191)),
    ),
    25: (
        ("biglotto_best_layout", Fraction(3635917, 10737573)),
        ("biglotto_best_layout", Fraction(52568843, 85900584)),
    ),
    30: (
        ("biglotto_best_layout", Fraction(29868893, 75163011)),
        ("biglotto_best_layout", Fraction(1795113, 2603048)),
    ),
    40: (
        ("biglotto_best_layout", Fraction(38195282, 75163011)),
        ("biglotto_best_layout", Fraction(6326275, 7809144)),
    ),
    54: (
        ("biglotto_best_layout", Fraction(48432532, 75163011)),
        ("biglotto_best_layout", Fraction(39432601, 42950292)),
    ),
}


def test_best_known_layouts_match_pinned_exact_probabilities() -> None:
    assert supported_ticket_counts() == tuple(sorted(EXPECTED_BEST_KNOWN))
    for ticket_count, expected in EXPECTED_BEST_KNOWN.items():
        for definition, (source, probability) in zip(WIN_DEFINITIONS, expected, strict=True):
            choice = best_known_layout(ticket_count, definition)
            assert choice is not None
            assert (choice.source, choice.probability) == (source, probability)
            assert len(choice.tickets) == ticket_count
            assert choice.structural_gain >= 0


def test_sealed_k10_beats_the_previous_table_under_both_definitions() -> None:
    from lottolab.application.biglotto_best_layout import BEST_LAYOUT_TICKETS

    for definition in WIN_DEFINITIONS:
        choice = best_known_layout(10, definition)
        assert choice is not None and choice.source == "sealed_geometry"
        assert choice.probability > exact_win_probability(BEST_LAYOUT_TICKETS[10], definition)


def test_random_probability_matches_independent_ticket_formula() -> None:
    assert random_win_probability(OFFICIAL_RANKED_PRIZE, 1) == Fraction(3629, 249711)
    assert random_win_probability(OFFICIAL_ANY_PRIZE, 1) == Fraction(7729, 249711)
    for definition in WIN_DEFINITIONS:
        single = random_win_probability(definition, 1)
        assert random_win_probability(definition, 10) == 1 - (1 - single) ** 10
    with pytest.raises(ValueError, match="positive"):
        random_win_probability(OFFICIAL_ANY_PRIZE, 0)
    with pytest.raises(ValueError, match="unsupported win definition"):
        random_win_probability("M3_PLUS", 1)


def test_remap_keeps_preferred_numbers_and_takes_best_geometry() -> None:
    generator = random.Random(20261211)
    for ticket_count in (5, 10, 20):
        tickets = tuple(
            tuple(generator.sample(range(1, 50), 6)) for _ in range(ticket_count)
        )
        for definition in WIN_DEFINITIONS:
            choice = best_known_layout(ticket_count, definition)
            assert choice is not None
            remapped = remap_to_best_known_layout(tickets, definition)
            assert portfolio_geometry_key(remapped) == portfolio_geometry_key(choice.tickets)
            assert exact_win_probability(remapped, definition) == choice.probability
            assert exact_win_probability(remapped, definition) >= exact_win_probability(
                tickets, definition
            )


def test_remap_gives_the_most_used_numbers_the_most_used_positions() -> None:
    # Ten copies of one ticket: its six numbers rank first, so they must all stay.
    tickets = ((49, 2, 10, 4, 7, 1),) * 10
    remapped = remap_to_best_known_layout(tickets, OFFICIAL_ANY_PRIZE)
    numbers = {number for ticket in remapped for number in ticket}
    assert {49, 2, 10, 4, 7, 1} <= numbers


def test_unsupported_counts_and_mismatched_layouts_are_rejected() -> None:
    fifteen = tuple(
        tuple(random.Random(index).sample(range(1, 50), 6)) for index in range(15)
    )
    with pytest.raises(ValueError, match="no known layout for 15 tickets"):
        remap_to_best_known_layout(fifteen, OFFICIAL_RANKED_PRIZE)
    with pytest.raises(ValueError, match="layout has 2 tickets"):
        remap_onto_layout(disjoint_layout(3), disjoint_layout(2))
    with pytest.raises(ValueError, match=r"1\.\.8"):
        disjoint_layout(9)
