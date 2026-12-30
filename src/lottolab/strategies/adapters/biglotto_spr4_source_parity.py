"""Source-parity successor for the optimized ensemble."""

# pyright: reportPrivateUsage=false
from __future__ import annotations

from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, PortfolioBetAdapter
from lottolab.strategies.adapters.biglotto_wave4 import _unified_optimized_ensemble_ticket

OPTIMIZED_ENSEMBLE_SOURCE_PARITY_ID = (
    "legacy_biglotto__optimized_ensemble__e05e0fde22d7__source_parity_v1"
)


class BigLottoOptimizedEnsembleSourceParityAdapter(PortfolioBetAdapter):
    """Original call-site's newest-first, 200-draw input order."""

    strategy_id = OPTIMIZED_ENSEMBLE_SOURCE_PARITY_ID
    strategy_name = "大樂透 ROI 優化集成（來源對齊修正版）"  # noqa: RUF001
    strategy_version = "v1.0+source_parity_v1"
    min_history = 1
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    native_ticket_count = 1

    def _predict_all(
        self, history: tuple[CausalDrawRow, ...], lottery_type: LotteryType
    ) -> tuple[tuple[int, ...], ...]:
        ordered_history = tuple(reversed(history[-200:]))
        return (_unified_optimized_ensemble_ticket(ordered_history),)
