"""Best-known Power Lotto layout for 20 tickets from the PWS2 tabu search.

Copied from ``docs/certificates/p638-k16-k20-search-pws2.json`` (task PWS2): the
fast exact tabu objective found it without reading any draw, and the helper's
incremental tables, its direct full count and the Python bitset enumeration
agree on it. Best known, not proven optimal. Registered fixed strategies keep
their frozen tickets; only ``current_best_power`` reads this catalog.
"""

from __future__ import annotations

from collections.abc import Mapping
from fractions import Fraction
from types import MappingProxyType

from lottolab.application.other_lottery_searched_layouts_r1 import PowerLayout

POWER_LAYOUTS_R5: Mapping[int, tuple[PowerLayout, Fraction]] = MappingProxyType(
    {
        20: (
            (
                ((1, 2, 7, 11, 25, 28), 5),
                ((1, 6, 7, 13, 22, 28), 8),
                ((1, 7, 13, 21, 25, 33), 4),
                ((2, 6, 11, 12, 22, 28), 4),
                ((2, 11, 12, 21, 25, 33), 8),
                ((3, 4, 5, 16, 18, 38), 6),
                ((3, 4, 10, 20, 32, 34), 3),
                ((3, 4, 23, 29, 31, 37), 1),
                ((5, 14, 20, 27, 32, 36), 1),
                ((5, 16, 19, 23, 36, 37), 3),
                ((6, 12, 13, 21, 22, 33), 5),
                ((8, 14, 17, 18, 30, 31), 7),
                ((8, 15, 24, 26, 30, 35), 6),
                ((8, 17, 18, 26, 27, 29), 2),
                ((9, 10, 17, 19, 32, 37), 6),
                ((9, 14, 15, 31, 35, 38), 2),
                ((9, 17, 18, 24, 30, 38), 1),
                ((9, 24, 27, 29, 35, 38), 7),
                ((10, 15, 16, 19, 26, 34), 7),
                ((20, 23, 24, 30, 34, 36), 2),
            ),
            Fraction(3132727, 3155064),
        ),
    }
)
