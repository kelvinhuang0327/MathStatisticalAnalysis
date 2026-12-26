"""BIG_LOTTO successors that wait for their source algorithms' full windows.

Each adapter inherits its frozen parent's ticket generator unchanged. The only
behavior change is an explicit minimum-history gate equal to the longest
history window used by that source algorithm.
"""

from __future__ import annotations

from lottolab.strategies.adapters.biglotto_apriori import BigLottoAprioriPredictorAdapter
from lottolab.strategies.adapters.biglotto_disjoint_repair import (
    BigLottoAprioriDisjointRepairAdapter,
)
from lottolab.strategies.adapters.biglotto_wave12 import BigLottoNegativeSelectionBiglottoAdapter


class BigLottoAprioriWarmupSuccessorAdapter(BigLottoAprioriPredictorAdapter):
    """Apriori 2-7 ticket portfolio gated on its 150-draw source window."""

    strategy_id = "legacy_biglotto__predict_biglotto_apriori__cda690ae84c2__warmup_successor_v1"
    strategy_name = "大樂透 Apriori 關聯規則 2-7 注（150期暖身後繼版）"  # noqa: RUF001
    strategy_version = "v1.0"
    min_history = 150


class BigLottoAprioriDisjointRepairWarmupSuccessorAdapter(
    BigLottoAprioriDisjointRepairAdapter
):
    """Disjoint Apriori portfolio gated on its parent's 150-draw window."""

    strategy_id = (
        "legacy_biglotto__predict_biglotto_apriori__cda690ae84c2"
        "__disjoint_repair_v1__warmup_successor_v1"
    )
    strategy_name = "大樂透 Apriori 互斥修正版（150期暖身後繼版）"  # noqa: RUF001
    strategy_version = "v1.0"
    min_history = 150


class BigLottoNegativeSelectionWarmupSuccessorAdapter(
    BigLottoNegativeSelectionBiglottoAdapter
):
    """Negative-selection portfolio gated on its 100-draw source window."""

    strategy_id = "legacy_biglotto__negative_selection_biglotto__98f860c52cc2__warmup_successor_v1"
    strategy_name = "大樂透負向篩選（100期暖身後繼版）"  # noqa: RUF001
    strategy_version = "v1.0"
    min_history = 100


__all__ = [
    "BigLottoAprioriDisjointRepairWarmupSuccessorAdapter",
    "BigLottoAprioriWarmupSuccessorAdapter",
    "BigLottoNegativeSelectionWarmupSuccessorAdapter",
]
