"""Frozen K20 geometry used by the scheduler's 5.0.0 portfolio artifacts.

This module is deliberately separate from the current sealed-geometry source
because replay fingerprints include that source file. The K5 and K10 layouts
are identical across versions; only the K20 layout differs.
"""

from __future__ import annotations

from typing import Final

PORTFOLIO_METHOD_VERSION_V5: Final = "5.0.0"
PORTFOLIO_V5_K20_TICKETS: Final[tuple[tuple[int, ...], ...]] = (
    (1, 2, 34, 41, 42, 45),
    (1, 17, 22, 30, 33, 43),
    (2, 5, 33, 35, 40, 48),
    (3, 4, 10, 15, 26, 27),
    (3, 8, 13, 28, 31, 36),
    (3, 9, 12, 16, 29, 39),
    (4, 7, 36, 37, 39, 44),
    (4, 18, 20, 24, 28, 29),
    (5, 17, 25, 32, 41, 47),
    (6, 7, 9, 13, 18, 26),
    (6, 10, 11, 16, 24, 36),
    (6, 20, 31, 34, 38, 44),
    (7, 8, 10, 14, 19, 29),
    (8, 9, 11, 15, 20, 46),
    (11, 12, 14, 18, 23, 31),
    (12, 13, 15, 19, 24, 37),
    (16, 19, 23, 26, 28, 46),
    (21, 25, 30, 38, 45, 48),
    (21, 32, 40, 42, 43, 49),
    (22, 27, 35, 45, 47, 49),
)
PORTFOLIO_V5_K20_SHA256: Final = "bc755e9b674e2ff37dac0fc8b52bb9f01bfd5a2bf90fc5f9f245dbb049c0ae86"
PORTFOLIO_V5_K20_ANY_PRIZE_PROBABILITY: Final = "1863012/3579191"

__all__ = [
    "PORTFOLIO_METHOD_VERSION_V5",
    "PORTFOLIO_V5_K20_ANY_PRIZE_PROBABILITY",
    "PORTFOLIO_V5_K20_SHA256",
    "PORTFOLIO_V5_K20_TICKETS",
]
