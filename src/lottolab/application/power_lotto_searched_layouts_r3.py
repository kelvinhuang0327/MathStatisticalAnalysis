"""R3 searched POWER_LOTTO layouts with exact, reproducible certificates.

These five layouts were produced by seeded, time-limited optimization without
historical draws. They are candidates, not proven optima.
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
from lottolab.application.power_lotto_exact import exact_power_success

POWER_LAYOUTS_R3: Mapping[int, tuple[tuple[PowerTicket, ...], Fraction]] = MappingProxyType(
    {11: ((((2, 15, 17, 19, 28, 37), 2),
       ((1, 3, 4, 14, 16, 25), 4),
       ((8, 10, 11, 22, 29, 34), 6),
       ((10, 18, 23, 27, 30, 38), 1),
       ((3, 22, 24, 31, 36, 38), 8),
       ((6, 8, 24, 32, 33, 36), 1),
       ((7, 18, 20, 21, 23, 32), 3),
       ((4, 5, 27, 29, 33, 34), 8),
       ((9, 11, 12, 13, 26, 35), 5),
       ((5, 6, 9, 12, 30, 31), 6),
       ((7, 13, 20, 21, 26, 35), 7)),
      Fraction(7913, 9044)),
 12: ((((3, 4, 12, 15, 23, 38), 5),
       ((9, 13, 20, 22, 28, 32), 4),
       ((3, 4, 12, 18, 31, 38), 1),
       ((8, 10, 17, 18, 31, 32), 8),
       ((2, 14, 24, 30, 33, 36), 6),
       ((7, 10, 21, 25, 26, 27), 2),
       ((9, 25, 26, 29, 35, 37), 3),
       ((1, 6, 7, 11, 20, 28), 8),
       ((1, 5, 16, 17, 29, 35), 2),
       ((2, 13, 14, 30, 33, 34), 7),
       ((6, 8, 11, 19, 34, 37), 4),
       ((5, 16, 19, 21, 22, 27), 3)),
      Fraction(6621973, 7361816)),
 15: ((((2, 4, 10, 17, 25, 31), 6),
       ((13, 20, 23, 28, 29, 30), 2),
       ((12, 17, 25, 31, 32, 34), 4),
       ((2, 4, 15, 17, 32, 34), 5),
       ((19, 24, 26, 29, 30, 38), 3),
       ((3, 5, 24, 26, 36, 38), 2),
       ((3, 13, 14, 19, 20, 22), 1),
       ((1, 8, 11, 23, 35, 37), 1),
       ((1, 6, 9, 22, 27, 37), 7),
       ((6, 9, 16, 18, 21, 27), 8),
       ((3, 8, 13, 20, 28, 36), 3),
       ((5, 7, 10, 25, 31, 33), 5),
       ((7, 12, 15, 32, 33, 34), 6),
       ((2, 4, 7, 10, 15, 33), 4),
       ((11, 14, 16, 18, 21, 35), 7)),
      Fraction(572575, 596904)),
 18: ((((1, 7, 13, 17, 21, 25), 8),
       ((1, 2, 13, 21, 22, 28), 5),
       ((2, 7, 12, 13, 17, 22), 4),
       ((1, 6, 11, 21, 25, 28), 4),
       ((3, 5, 18, 19, 23, 27), 2),
       ((9, 19, 24, 26, 27, 34), 1),
       ((3, 18, 26, 27, 36, 37), 3),
       ((4, 8, 14, 16, 29, 34), 2),
       ((4, 14, 15, 24, 32, 38), 7),
       ((3, 16, 23, 34, 35, 37), 1),
       ((5, 9, 19, 20, 23, 35), 3),
       ((4, 5, 18, 20, 34, 36), 1),
       ((6, 7, 11, 12, 17, 25), 5),
       ((2, 6, 11, 12, 22, 28), 8),
       ((8, 10, 29, 30, 31, 33), 7),
       ((8, 16, 24, 30, 33, 38), 6),
       ((9, 20, 26, 35, 36, 37), 2),
       ((10, 14, 15, 29, 31, 32), 6)),
      Fraction(53401, 54131)),
 20: ((((11, 12, 13, 21, 24, 28), 8),
       ((2, 6, 11, 12, 22, 24), 5),
       ((6, 21, 22, 24, 25, 28), 4),
       ((1, 2, 7, 11, 12, 13), 4),
       ((10, 17, 23, 27, 35, 37), 2),
       ((5, 8, 18, 19, 36, 37), 3),
       ((3, 5, 16, 18, 34, 37), 6),
       ((8, 19, 26, 31, 35, 36), 7),
       ((15, 17, 20, 23, 29, 33), 6),
       ((4, 9, 15, 26, 29, 32), 2),
       ((4, 10, 16, 19, 30, 36), 1),
       ((1, 7, 13, 21, 25, 28), 5),
       ((1, 2, 6, 7, 22, 25), 8),
       ((3, 10, 16, 31, 34, 35), 3),
       ((8, 9, 18, 23, 34, 38), 1),
       ((4, 20, 27, 32, 33, 38), 7),
       ((9, 14, 15, 17, 23, 30), 7),
       ((9, 14, 27, 30, 32, 38), 6),
       ((14, 20, 26, 30, 33, 38), 2),
       ((3, 5, 14, 27, 29, 31), 1)),
      Fraction(7308933, 7361816))}
)


def current_best_power(ticket_count: int) -> BestKnown[PowerTicket] | None:
    """Return the best exact known layout, retaining ties with the existing source."""
    known = best_known_power(ticket_count)
    from lottolab.application.power_lotto_searched_layouts_r2 import POWER_LAYOUTS_R2

    previous = POWER_LAYOUTS_R2.get(ticket_count)
    if previous is not None and (known is None or previous[1] > known.probability):
        known = BestKnown(previous[0], previous[1], "search")
    candidate = POWER_LAYOUTS_R3.get(ticket_count)
    if candidate is None:
        return known
    tickets, probability = candidate
    if exact_power_success(tickets) != probability:
        raise ValueError(f"R3 certificate mismatch for K={ticket_count}")
    if known is not None and known.probability >= probability:
        return known
    return BestKnown(tickets, probability, "search-r3")
