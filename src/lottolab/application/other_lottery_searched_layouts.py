"""Best-known 539 and Power Lotto layouts for at least one official prize.

The R1 catalog remains byte-for-byte frozen for historical reports. Override
only strict improvements here. These layouts are not proven optimal.
"""

from __future__ import annotations

from collections.abc import Mapping
from fractions import Fraction
from types import MappingProxyType

from lottolab.application import other_lottery_searched_layouts_r1 as r1
from lottolab.application.other_lottery_searched_layouts_r1 import (
    PowerLayout as PowerLayout,
)
from lottolab.application.other_lottery_searched_layouts_r1 import (
    T539Layout as T539Layout,
)

SEARCHED_T539_LAYOUTS: Mapping[int, tuple[T539Layout, Fraction]] = MappingProxyType(
    {
        **r1.SEARCHED_T539_LAYOUTS,
        # Each pair among the first four tickets shares a different number.
        9: (
            (
                (1, 2, 4, 7, 8),
                (1, 3, 5, 9, 10),
                (2, 3, 6, 11, 12),
                (4, 5, 6, 13, 14),
                (15, 16, 17, 18, 19),
                (20, 21, 22, 23, 24),
                (25, 26, 27, 28, 29),
                (30, 31, 32, 33, 34),
                (35, 36, 37, 38, 39),
            ),
            Fraction(150244, 191919),
        ),
    }
)

SEARCHED_POWER_LAYOUTS: Mapping[int, tuple[PowerLayout, Fraction]] = MappingProxyType(
    {
        **r1.SEARCHED_POWER_LAYOUTS,
        # The two tickets with zone 2 value 1 are disjoint. Each shares two
        # first-zone numbers with each of the tickets carrying 3, 4 and 5.
        9: (
            (
                ((1, 2, 3, 4, 5, 6), 3),
                ((1, 2, 7, 8, 13, 14), 1),
                ((3, 4, 9, 10, 15, 16), 1),
                ((5, 6, 11, 12, 17, 18), 2),
                ((7, 8, 9, 10, 11, 12), 4),
                ((13, 14, 15, 16, 19, 20), 5),
                ((21, 22, 23, 24, 25, 26), 6),
                ((27, 28, 29, 30, 31, 32), 7),
                ((33, 34, 35, 36, 37, 38), 8),
            ),
            Fraction(1292633, 1577532),
        ),
    }
)
