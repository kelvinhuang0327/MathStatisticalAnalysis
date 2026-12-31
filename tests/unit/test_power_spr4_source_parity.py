"""Synthetic donor goldens for the Power source-ranking successors."""

from __future__ import annotations

import random

import pytest

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.powerlotto_spr4_source_parity import SPR4_RANK_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave1 import P638HistoryRow

_GOLDENS = (
    ("power_apriori_2bet", 30, ((8, 9, 12, 22, 34, 35), (6, 13, 14, 23, 25, 26))),
    ("power_apriori_2bet", 100, ((4, 5, 6, 12, 13, 34), (8, 26, 28, 29, 30, 33))),
    ("power_apriori_2bet", 500, ((1, 2, 4, 9, 24, 28), (12, 16, 20, 29, 32, 33))),
    ("lag_reversion_2bet", 30, ((5, 11, 14, 17, 21, 25), (3, 7, 8, 23, 26, 37))),
    ("lag_reversion_2bet", 100, ((2, 8, 15, 16, 26, 28), (6, 9, 14, 22, 33, 34))),
    ("lag_reversion_2bet", 500, ((3, 17, 18, 21, 30, 35), (12, 20, 26, 29, 31, 33))),
    ("power_lead_lag_2bet", 30, ((2, 5, 6, 12, 19, 29), (4, 22, 26, 28, 34, 38))),
    ("power_lead_lag_2bet", 100, ((6, 9, 13, 20, 29, 34), (2, 4, 14, 25, 26, 35))),
    ("power_lead_lag_2bet", 500, ((6, 9, 16, 31, 33, 38), (1, 4, 7, 17, 28, 29))),
    ("power_momentum_2bet", 30, ((6, 11, 12, 19, 22, 35), (3, 4, 8, 9, 18, 37))),
    ("power_momentum_2bet", 100, ((4, 18, 20, 23, 27, 31), (1, 13, 24, 25, 29, 30))),
    ("power_momentum_2bet", 500, ((5, 7, 15, 16, 28, 34), (13, 14, 25, 26, 37, 38))),
)


def _history() -> tuple[P638HistoryRow, ...]:
    rng = random.Random(20261229)
    rows: list[P638HistoryRow] = []
    for index in range(550):
        rows.append(
            P638HistoryRow(
                draw=str(index + 1),
                date=f"2026-{index % 12 + 1:02d}-{index % 28 + 1:02d}",
                numbers=tuple(sorted(rng.sample(range(1, 39), 6))),
                second_number=rng.randrange(1, 9),
            )
        )
    return tuple(rows)


@pytest.mark.parametrize(("source_id", "count", "expected"), _GOLDENS)
def test_first_zone_matches_pinned_donor_goldens(
    source_id: str, count: int, expected: tuple[tuple[int, ...], ...]
) -> None:
    spec = next(
        candidate
        for candidate in SPR4_RANK_STRATEGIES
        if candidate.strategy_id == f"{source_id}__source_parity_v1"
    )
    tickets = spec.get_bets(_history()[:count], LotteryType.POWER_LOTTO)
    assert tuple(first for first, _second in tickets) == expected
