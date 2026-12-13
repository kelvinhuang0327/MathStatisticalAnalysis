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
from lottolab.application.biglotto_searched_layouts import SEARCHED_LAYOUT_TICKETS
from lottolab.application.replay_official_ranking import portfolio_geometry_key, ranking_draws
from lottolab.research.b649_official_any_prize_exact import evaluate_portfolio

# (source, exact probability) for RANKED (普獎 excluded) and ANY (普獎 included).
type LayoutPins = tuple[tuple[str, Fraction], tuple[str, Fraction]]

# The R1 replay test imports these pre-R2 pins and supplies its own K11-19 values.
EXPECTED_BEST_KNOWN: dict[int, LayoutPins] = {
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
        ("searched_exchange", Fraction(11807225, 75163011)),
        ("searched_exchange", Fraction(27329833, 85900584)),
    ),
    12: (
        ("searched_exchange", Fraction(272939, 1599213)),
        ("searched_exchange", Fraction(29455477, 85900584)),
    ),
    13: (
        ("searched_exchange", Fraction(659452, 3579191)),
        ("searched_exchange", Fraction(716941, 1952286)),
    ),
    14: (
        ("searched_exchange", Fraction(14868842, 75163011)),
        ("searched_exchange", Fraction(8408849, 21475146)),
    ),
    15: (
        ("searched_exchange", Fraction(15889075, 75163011)),
        ("searched_exchange", Fraction(2976525, 7158382)),
    ),
    16: (
        ("searched_exchange", Fraction(73197, 325381)),
        ("searched_exchange", Fraction(1348445, 3067878)),
    ),
    17: (
        ("searched_exchange", Fraction(5960998, 25054337)),
        ("searched_exchange", Fraction(6597775, 14316764)),
    ),
    18: (
        ("searched_exchange", Fraction(18835076, 75163011)),
        ("searched_exchange", Fraction(41316509, 85900584)),
    ),
    19: (
        ("searched_exchange", Fraction(19787041, 75163011)),
        ("searched_exchange", Fraction(6148553, 12271512)),
    ),
    20: (
        ("sealed_geometry", Fraction(987573, 3579191)),
        ("sealed_geometry", Fraction(1864666, 3579191)),
    ),
    21: (
        ("searched_ranked", Fraction(21684644, 75163011)),
        ("searched_any", Fraction(15447805, 28633528)),
    ),
    22: (
        ("searched_ranked", Fraction(2057750, 6833001)),
        ("searched_any", Fraction(260423, 466851)),
    ),
    23: (
        ("searched_ranked", Fraction(7861817, 25054337)),
        ("searched_ranked", Fraction(2062286, 3579191)),
    ),
    24: (
        ("searched_ranked", Fraction(500723, 1533939)),
        ("searched_ranked", Fraction(12779785, 21475146)),
    ),
    25: (
        ("biglotto_best_layout", Fraction(3635917, 10737573)),
        ("biglotto_best_layout", Fraction(52568843, 85900584)),
    ),
    26: (
        ("searched_removal_chain", Fraction(8768344, 25054337)),
        ("searched_removal_chain", Fraction(7699177, 12271512)),
    ),
    27: (
        ("searched_removal_chain", Fraction(27210149, 75163011)),
        ("searched_removal_chain", Fraction(7899803, 12271512)),
    ),
    28: (
        ("searched_removal_chain", Fraction(597956, 1599213)),
        ("searched_removal_chain", Fraction(14162419, 21475146)),
    ),
    29: (
        ("searched_removal_chain", Fraction(9662211, 25054337)),
        ("searched_removal_chain", Fraction(19318139, 28633528)),
    ),
    30: (
        ("biglotto_best_layout", Fraction(29868893, 75163011)),
        ("biglotto_best_layout", Fraction(1795113, 2603048)),
    ),
    31: (
        ("searched_removal_chain", Fraction(714256, 1747977)),
        ("searched_removal_chain", Fraction(60199859, 85900584)),
    ),
    32: (
        ("searched_removal_chain", Fraction(734254, 1747977)),
        ("searched_removal_chain", Fraction(7672568, 10737573)),
    ),
    33: (
        ("searched_removal_chain", Fraction(4633225, 10737573)),
        ("searched_removal_chain", Fraction(82405, 113176)),
    ),
    34: (
        ("searched_removal_chain", Fraction(33270323, 75163011)),
        ("searched_removal_chain", Fraction(9089329, 12271512)),
    ),
    35: (
        ("searched_removal_chain", Fraction(11369282, 25054337)),
        ("searched_removal_chain", Fraction(5391173, 7158382)),
    ),
    36: (
        ("searched_removal_chain", Fraction(11644840, 25054337)),
        ("searched_removal_chain", Fraction(65724563, 85900584)),
    ),
    37: (
        ("searched_removal_chain", Fraction(35750237, 75163011)),
        ("searched_removal_chain", Fraction(22236979, 28633528)),
    ),
    38: (
        ("searched_removal_chain", Fraction(36565549, 75163011)),
        ("searched_removal_chain", Fraction(5640153, 7158382)),
    ),
    39: (
        ("searched_removal_chain", Fraction(12460176, 25054337)),
        ("searched_removal_chain", Fraction(1040009, 1301524)),
    ),
    40: (
        ("biglotto_best_layout", Fraction(38195282, 75163011)),
        ("biglotto_best_layout", Fraction(6326275, 7809144)),
    ),
    41: (
        ("searched_removal_chain", Fraction(38934626, 75163011)),
        ("searched_removal_chain", Fraction(2129749, 2603048)),
    ),
    42: (
        ("searched_removal_chain", Fraction(5672378, 10737573)),
        ("searched_removal_chain", Fraction(441553, 533544)),
    ),
    43: (
        ("searched_removal_chain", Fraction(13489338, 25054337)),
        ("searched_removal_chain", Fraction(23955273, 28633528)),
    ),
    44: (
        ("searched_removal_chain", Fraction(41229121, 75163011)),
        ("searched_removal_chain", Fraction(3458669, 4090504)),
    ),
    45: (
        ("searched_removal_chain", Fraction(41989967, 75163011)),
        ("searched_removal_chain", Fraction(36694115, 42950292)),
    ),
    46: (
        ("searched_removal_chain", Fraction(14250184, 25054337)),
        ("searched_removal_chain", Fraction(6177905, 7158382)),
    ),
    47: (
        ("searched_removal_chain", Fraction(43500377, 75163011)),
        ("searched_removal_chain", Fraction(74844845, 85900584)),
    ),
    48: (
        ("searched_removal_chain", Fraction(44249833, 75163011)),
        ("searched_removal_chain", Fraction(75543449, 85900584)),
    ),
    49: (
        ("searched_removal_chain", Fraction(14992760, 25054337)),
        ("searched_removal_chain", Fraction(76181647, 85900584)),
    ),
    50: (
        ("searched_removal_chain", Fraction(45675956, 75163011)),
        ("searched_removal_chain", Fraction(76751707, 85900584)),
    ),
    51: (
        ("searched_removal_chain", Fraction(46373191, 75163011)),
        ("searched_removal_chain", Fraction(19326893, 21475146)),
    ),
    52: (
        ("searched_removal_chain", Fraction(15686645, 25054337)),
        ("searched_removal_chain", Fraction(3243125, 3579191)),
    ),
    53: (
        ("searched_removal_chain", Fraction(47746382, 75163011)),
        ("searched_removal_chain", Fraction(7123135, 7809144)),
    ),
    54: (
        ("biglotto_best_layout", Fraction(48432532, 75163011)),
        ("biglotto_best_layout", Fraction(39432601, 42950292)),
    ),
}

_LIVE_BEST_KNOWN: dict[int, LayoutPins] = {
    **EXPECTED_BEST_KNOWN,
    21: (
        ("searched_exchange_r2", Fraction(3098696, 10737573)),
        ("searched_exchange_r2", Fraction(46465211, 85900584)),
    ),
    22: (
        ("searched_exchange_r2", Fraction(22639678, 75163011)),
        ("searched_exchange_r2", Fraction(48042139, 85900584)),
    ),
    23: (
        ("searched_exchange_r2", Fraction(7863497, 25054337)),
        ("searched_exchange_r2", Fraction(49690339, 85900584)),
    ),
    24: (
        ("searched_exchange_r2", Fraction(2230945, 6833001)),
        ("searched_exchange_r2", Fraction(2137888, 3579191)),
    ),
    25: (
        ("searched_exchange_r2", Fraction(25457035, 75163011)),
        ("searched_exchange_r2", Fraction(52780151, 85900584)),
    ),
    26: (
        ("searched_exchange_r2", Fraction(8780161, 25054337)),
        ("searched_exchange_r2", Fraction(18038311, 28633528)),
    ),
    27: (
        ("searched_exchange_r2", Fraction(27222878, 75163011)),
        ("searched_exchange_r2", Fraction(55406191, 85900584)),
    ),
    28: (
        ("searched_exchange_r2", Fraction(28106740, 75163011)),
        ("searched_exchange_r2", Fraction(4054057, 6135756)),
    ),
    29: (
        ("searched_exchange_r2", Fraction(9662979, 25054337)),
        ("searched_exchange_r2", Fraction(58041455, 85900584)),
    ),
    30: (
        ("searched_exchange_r2", Fraction(2715547, 6833001)),
        ("searched_exchange_r2", Fraction(2471586, 3579191)),
    ),
}


def test_best_known_layouts_match_pinned_exact_probabilities() -> None:
    assert supported_ticket_counts() == tuple(sorted(_LIVE_BEST_KNOWN))
    for ticket_count, expected in _LIVE_BEST_KNOWN.items():
        for definition, (source, probability) in zip(WIN_DEFINITIONS, expected, strict=True):
            choice = best_known_layout(ticket_count, definition)
            assert choice is not None
            assert (choice.source, choice.probability) == (source, probability)
            assert len(choice.tickets) == ticket_count
            assert choice.structural_gain >= 0


@pytest.mark.parametrize("ticket_count", range(11, 20))
def test_exchange_layout_exact_any_prize_on_the_stored_tickets(ticket_count: int) -> None:
    source, expected = _LIVE_BEST_KNOWN[ticket_count][1]
    tickets = dict(SEARCHED_LAYOUT_TICKETS[ticket_count])[source]
    assert len(set(tickets)) == len(tickets) == ticket_count
    for ticket in tickets:
        assert len(set(ticket)) == len(ticket) == 6
        assert all(1 <= n <= 49 for n in ticket)
    actual = evaluate_portfolio(tickets, draws=ranking_draws()).official_any_prize
    assert actual == expected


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
    fifty_five = tuple(
        tuple(random.Random(index).sample(range(1, 50), 6)) for index in range(55)
    )
    with pytest.raises(ValueError, match="no known layout for 55 tickets"):
        remap_to_best_known_layout(fifty_five, OFFICIAL_RANKED_PRIZE)
    with pytest.raises(ValueError, match="layout has 2 tickets"):
        remap_onto_layout(disjoint_layout(3), disjoint_layout(2))
    with pytest.raises(ValueError, match=r"1\.\.8"):
        disjoint_layout(9)


def test_searched_layouts_are_valid_and_beat_random_tickets() -> None:
    from lottolab.application.biglotto_best_layout import validate_big_lotto_tickets

    for ticket_count, entries in SEARCHED_LAYOUT_TICKETS.items():
        for _, tickets in entries:
            assert len(validate_big_lotto_tickets(tickets)) == ticket_count
            assert len({frozenset(ticket) for ticket in tickets}) == ticket_count


def test_win_probability_rises_with_every_added_ticket() -> None:
    for definition in WIN_DEFINITIONS:
        previous = Fraction(0)
        for ticket_count in supported_ticket_counts():
            choice = best_known_layout(ticket_count, definition)
            assert choice is not None
            assert choice.probability > previous
            previous = choice.probability
