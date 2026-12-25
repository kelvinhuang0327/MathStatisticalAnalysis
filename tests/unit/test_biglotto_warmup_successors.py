from __future__ import annotations

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow
from lottolab.strategies.adapters.biglotto_apriori import BigLottoAprioriPredictorAdapter
from lottolab.strategies.adapters.biglotto_disjoint_repair import (
    BigLottoAprioriDisjointRepairAdapter,
)
from lottolab.strategies.adapters.biglotto_warmup_successors import (
    BigLottoAprioriDisjointRepairWarmupSuccessorAdapter,
    BigLottoAprioriWarmupSuccessorAdapter,
    BigLottoNegativeSelectionWarmupSuccessorAdapter,
)
from lottolab.strategies.adapters.biglotto_wave12 import BigLottoNegativeSelectionBiglottoAdapter


def _history(count: int) -> tuple[CausalDrawRow, ...]:
    return tuple(
        CausalDrawRow(
            draw=f"synthetic-{index:04d}",
            date=f"2020-{index // 28 + 1:02d}-{index % 28 + 1:02d}",
            numbers=tuple(sorted(((index * 11 + offset * 7) % 49) + 1 for offset in range(6))),
        )
        for index in range(count)
    )


def test_successors_use_source_window_lengths_without_changing_parent_tickets() -> None:
    cases = (
        (
            BigLottoAprioriPredictorAdapter,
            BigLottoAprioriWarmupSuccessorAdapter,
            150,
        ),
        (
            BigLottoAprioriDisjointRepairAdapter,
            BigLottoAprioriDisjointRepairWarmupSuccessorAdapter,
            150,
        ),
        (
            BigLottoNegativeSelectionBiglottoAdapter,
            BigLottoNegativeSelectionWarmupSuccessorAdapter,
            100,
        ),
    )

    for parent_type, successor_type, threshold in cases:
        parent = parent_type()
        successor = successor_type()
        assert parent.strategy_id != successor.strategy_id
        assert successor.min_history == threshold
        assert successor.get_bets(_history(threshold), LotteryType.BIG_LOTTO) == parent.get_bets(
            _history(threshold), LotteryType.BIG_LOTTO
        )
