"""Exact best-known Big Lotto layouts from the K21-K54 R3 search."""

from __future__ import annotations

from collections.abc import Mapping
from fractions import Fraction
from types import MappingProxyType

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    Tickets,
    best_known_layout,
)
from lottolab.application.other_lottery_layout_search import BestKnown

# Populated only with certified layouts that beat the frozen catalog.
BIG_LOTTO_LAYOUTS_R3: Mapping[int, tuple[Tickets, Fraction]] = MappingProxyType(
    {
        22: (
            (
                (1, 3, 5, 8, 24, 39),
                (1, 4, 11, 14, 18, 26),
                (1, 6, 7, 9, 22, 44),
                (2, 7, 20, 23, 26, 39),
                (2, 10, 11, 12, 13, 22),
                (2, 14, 16, 17, 24, 44),
                (3, 6, 10, 14, 15, 23),
                (3, 17, 19, 22, 26, 29),
                (4, 6, 8, 12, 19, 20),
                (4, 9, 13, 15, 24, 25),
                (5, 9, 12, 17, 18, 23),
                (5, 11, 15, 20, 29, 44),
                (7, 8, 10, 16, 18, 29),
                (13, 31, 34, 38, 40, 42),
                (19, 28, 39, 42, 45, 48),
                (21, 27, 32, 34, 37, 48),
                (21, 35, 38, 43, 45, 47),
                (25, 27, 30, 31, 41, 45),
                (25, 35, 40, 46, 48, 49),
                (27, 33, 36, 42, 47, 49),
                (28, 30, 33, 37, 40, 43),
                (28, 32, 36, 38, 41, 46),
            ),
            Fraction(48_045_568, 85_900_584),
        ),
        32: (
            (
                (5, 8, 21, 36, 38, 42),
                (1, 9, 18, 27, 34, 49),
                (4, 8, 10, 29, 31, 45),
                (2, 4, 15, 22, 39, 41),
                (3, 11, 22, 28, 36, 49),
                (3, 8, 14, 16, 18, 44),
                (10, 12, 15, 38, 44, 48),
                (2, 12, 17, 25, 28, 32),
                (1, 5, 16, 23, 41, 48),
                (3, 20, 31, 34, 35, 42),
                (3, 24, 25, 38, 39, 45),
                (1, 2, 6, 30, 35, 43),
                (13, 18, 24, 31, 33, 36),
                (15, 19, 25, 26, 30, 34),
                (6, 17, 26, 39, 40, 48),
                (13, 19, 23, 35, 44, 45),
                (6, 20, 23, 27, 28, 47),
                (6, 29, 32, 33, 34, 46),
                (10, 16, 32, 36, 37, 39),
                (7, 11, 14, 21, 23, 31),
                (7, 9, 12, 13, 26, 41),
                (1, 8, 11, 19, 20, 46),
                (4, 7, 17, 37, 38, 47),
                (10, 19, 21, 24, 40, 41),
                (4, 14, 28, 33, 42, 43),
                (13, 14, 22, 25, 47, 48),
                (9, 15, 16, 17, 29, 43),
                (5, 24, 27, 30, 44, 46),
                (20, 30, 33, 40, 45, 49),
                (5, 12, 18, 22, 37, 43),
                (21, 26, 35, 46, 47, 49),
                (2, 27, 29, 37, 40, 42),
            ),
            Fraction(61623831, 85900584),
        ),
    }
)


def current_best_big_lotto(ticket_count: int) -> BestKnown[tuple[int, ...]] | None:
    """Return the highest exact-probability layout known for this ticket count."""
    known = best_known_layout(ticket_count, OFFICIAL_ANY_PRIZE)
    candidate = BIG_LOTTO_LAYOUTS_R3.get(ticket_count)
    if candidate is not None and (known is None or candidate[1] > known.probability):
        return BestKnown(candidate[0], candidate[1], "search-r3")
    if known is None:
        return None
    return BestKnown(known.tickets, known.probability, known.source)


__all__ = ["BIG_LOTTO_LAYOUTS_R3", "current_best_big_lotto"]
