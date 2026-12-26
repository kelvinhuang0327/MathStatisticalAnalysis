"""Best-known Power Lotto layouts for improved K values from the R3 SA search.

Copied from ``docs/research/matrix-native-results/p638-k10-k20-anneal-search-r3.json``
(task PWS1), which ran exact simulated annealing (>= 1,800 CPU seconds and 3
seeds per K) without reading any draw. Best known, not proven optimal.

``best_known_power`` and ``POWER_LAYOUTS_R2`` stay untouched so registered fixed
reference strategies keep replaying their frozen tickets. Display and ticket
tools read ``current_best_power``, which picks the highest exact probability
among registered, R2, and R3 layouts.
"""

from __future__ import annotations

from collections.abc import Mapping
from fractions import Fraction
from types import MappingProxyType

from lottolab.application.other_lottery_layout_search import (
    BestKnown,
    PowerTicket,
    best_known_power,
)
from lottolab.application.other_lottery_searched_layouts_r1 import PowerLayout

POWER_LAYOUTS_R3: Mapping[int, tuple[PowerLayout, Fraction]] = MappingProxyType(
    {
        11: (
            (
                ((1, 2, 20, 27, 28, 33), 5),
                ((3, 4, 15, 22, 34, 36), 8),
                ((3, 6, 8, 12, 16, 21), 4),
                ((4, 5, 11, 13, 22, 32), 1),
                ((5, 12, 25, 32, 35, 38), 8),
                ((6, 8, 23, 26, 29, 31), 2),
                ((7, 10, 11, 14, 17, 24), 6),
                ((7, 15, 30, 34, 35, 38), 1),
                ((9, 16, 18, 19, 21, 37), 7),
                ((9, 19, 26, 29, 31, 37), 3),
                ((13, 18, 23, 25, 30, 36), 4),
            ),
            Fraction(6441223, 7361816),
        ),
        12: (
            (
                ((1, 2, 8, 9, 16, 25), 8),
                ((1, 5, 7, 16, 24, 28), 2),
                ((2, 4, 9, 15, 18, 19), 2),
                ((3, 4, 7, 12, 20, 29), 3),
                ((3, 12, 23, 25, 33, 34), 4),
                ((5, 15, 18, 21, 23, 28), 8),
                ((6, 10, 14, 30, 36, 37), 5),
                ((6, 11, 13, 14, 30, 37), 1),
                ((8, 20, 21, 26, 29, 32), 4),
                ((11, 13, 27, 31, 35, 38), 6),
                ((17, 22, 27, 31, 35, 38), 7),
                ((19, 24, 26, 32, 33, 34), 3),
            ),
            Fraction(2484509, 2760681),
        ),
        15: (
            (
                ((1, 2, 31, 32, 34, 37), 5),
                ((1, 4, 7, 29, 32, 37), 6),
                ((1, 7, 17, 32, 34, 38), 4),
                ((2, 4, 12, 29, 31, 37), 4),
                ((2, 12, 17, 31, 34, 38), 6),
                ((3, 6, 11, 16, 20, 36), 7),
                ((3, 10, 13, 16, 18, 36), 8),
                ((4, 7, 12, 17, 29, 38), 5),
                ((5, 6, 14, 19, 23, 24), 1),
                ((5, 9, 14, 21, 26, 28), 2),
                ((5, 14, 15, 21, 22, 35), 3),
                ((8, 9, 19, 26, 30, 33), 3),
                ((8, 22, 23, 30, 33, 35), 2),
                ((10, 13, 18, 24, 25, 27), 7),
                ((11, 15, 20, 25, 27, 28), 1),
            ),
            Fraction(3028129, 3155064),
        ),
        16: (
            (
                ((1, 7, 11, 15, 30, 35), 1),
                ((1, 7, 16, 27, 30, 36), 8),
                ((2, 11, 15, 18, 34, 35), 8),
                ((2, 16, 18, 27, 34, 36), 1),
                ((3, 5, 14, 31, 37, 38), 3),
                ((3, 13, 17, 20, 21, 38), 7),
                ((4, 8, 9, 19, 23, 33), 5),
                ((4, 9, 19, 22, 24, 29), 6),
                ((4, 10, 19, 24, 28, 33), 4),
                ((5, 6, 26, 31, 32, 37), 7),
                ((5, 14, 20, 21, 25, 32), 2),
                ((6, 13, 17, 21, 25, 26), 3),
                ((6, 13, 17, 31, 37, 38), 2),
                ((8, 9, 12, 22, 23, 29), 4),
                ((8, 10, 12, 23, 28, 33), 6),
                ((10, 12, 22, 24, 28, 29), 5),
            ),
            Fraction(7198575, 7361816),
        ),
        17: (
            (
                ((1, 4, 14, 16, 21, 31), 2),
                ((1, 7, 9, 12, 16, 18), 1),
                ((2, 8, 10, 23, 25, 36), 3),
                ((2, 10, 11, 22, 25, 32), 4),
                ((2, 17, 22, 23, 32, 36), 7),
                ((3, 15, 27, 28, 29, 37), 8),
                ((3, 19, 24, 27, 28, 38), 6),
                ((3, 28, 30, 35, 37, 38), 5),
                ((4, 9, 12, 20, 31, 34), 1),
                ((5, 15, 19, 24, 27, 29), 5),
                ((5, 15, 29, 30, 35, 37), 6),
                ((5, 19, 24, 30, 35, 38), 8),
                ((6, 8, 10, 11, 25, 33), 7),
                ((6, 8, 17, 23, 33, 36), 4),
                ((6, 11, 17, 22, 32, 33), 3),
                ((7, 13, 18, 20, 26, 34), 2),
                ((9, 12, 13, 14, 21, 26), 1),
            ),
            Fraction(904340, 920227),
        ),
        18: (
            (
                ((1, 2, 13, 21, 22, 28), 5),
                ((1, 6, 11, 21, 25, 28), 4),
                ((1, 7, 13, 17, 21, 25), 8),
                ((2, 6, 11, 12, 22, 28), 8),
                ((2, 7, 12, 13, 17, 22), 4),
                ((3, 5, 18, 19, 23, 27), 2),
                ((3, 16, 23, 34, 35, 37), 1),
                ((3, 18, 26, 27, 36, 37), 3),
                ((4, 5, 18, 20, 34, 36), 1),
                ((4, 8, 14, 16, 29, 34), 2),
                ((4, 14, 15, 24, 32, 38), 7),
                ((5, 9, 19, 20, 23, 35), 3),
                ((6, 7, 11, 12, 17, 25), 5),
                ((8, 10, 29, 30, 31, 33), 7),
                ((8, 16, 24, 30, 33, 38), 6),
                ((9, 19, 24, 26, 27, 34), 1),
                ((9, 20, 26, 35, 36, 37), 2),
                ((10, 14, 15, 29, 31, 32), 6),
            ),
            Fraction(53401, 54131),
        ),
        20: (
            (
                ((1, 2, 7, 11, 25, 28), 5),
                ((1, 6, 7, 13, 22, 28), 8),
                ((1, 7, 13, 21, 25, 33), 4),
                ((2, 6, 11, 12, 22, 28), 4),
                ((2, 11, 12, 21, 25, 33), 8),
                ((3, 4, 10, 20, 32, 34), 3),
                ((3, 10, 16, 17, 23, 30), 1),
                ((3, 14, 19, 20, 35, 36), 6),
                ((4, 5, 8, 15, 23, 34), 2),
                ((4, 18, 26, 27, 31, 36), 7),
                ((5, 16, 19, 23, 36, 37), 3),
                ((5, 20, 24, 32, 34, 37), 1),
                ((6, 12, 13, 21, 22, 33), 5),
                ((8, 14, 15, 26, 29, 35), 1),
                ((8, 14, 17, 30, 35, 38), 7),
                ((8, 17, 24, 26, 29, 31), 6),
                ((9, 10, 16, 19, 29, 32), 7),
                ((9, 14, 24, 27, 31, 35), 2),
                ((9, 15, 18, 27, 30, 38), 6),
                ((17, 18, 26, 29, 37, 38), 2),
            ),
            Fraction(10964293, 11042724),
        ),
    }
)


def current_best_power(ticket_count: int) -> BestKnown[PowerTicket] | None:
    """Highest exact probability among registered, R2-R4 and PWS2 Power Lotto layouts."""
    known = best_known_power(ticket_count)
    from lottolab.application.power_lotto_searched_layouts_r2 import POWER_LAYOUTS_R2

    previous = POWER_LAYOUTS_R2.get(ticket_count)
    if previous is not None and (known is None or previous[1] > known.probability):
        known = BestKnown(previous[0], previous[1], "search")
    candidate = POWER_LAYOUTS_R3.get(ticket_count)
    if candidate is None:
        selected = known
    else:
        tickets, probability = candidate
        if known is not None and known.probability >= probability:
            selected = known
        else:
            selected = BestKnown(tickets, probability, "search-r3")
    from lottolab.application.power_lotto_searched_layouts_r4 import POWER_LAYOUTS_R4
    from lottolab.application.power_lotto_searched_layouts_r5 import POWER_LAYOUTS_R5

    for source, layouts in (("search-r4", POWER_LAYOUTS_R4), ("search-pws2", POWER_LAYOUTS_R5)):
        newest = layouts.get(ticket_count)
        if newest is not None and (selected is None or newest[1] > selected.probability):
            selected = BestKnown(newest[0], newest[1], source)
    return selected
