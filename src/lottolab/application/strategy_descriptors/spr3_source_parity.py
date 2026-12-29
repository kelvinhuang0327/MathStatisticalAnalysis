"""SPR3 source-parity Big Lotto repaired strategy descriptors."""

from __future__ import annotations

from lottolab.application.biglotto_layout_catalog import (
    OFFICIAL_ANY_PRIZE,
    remap_to_best_known_layout,
)
from lottolab.application.strategy_descriptors import StrategyDescriptor
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.base import CausalDrawRow, PortfolioBetAdapter
from lottolab.strategies.adapters.biglotto_spr3_source_parity import (
    BACKTEST_APRIORI_SOURCE_PARITY_ID,
    BigLottoAntiConsensusSourceParityAdapter,
    BigLottoBacktestAprioriSourceParityAdapter,
    BigLottoFrontendAutoOptimizeSourceParityAdapter,
    BigLottoFrontendUnifiedEnsembleCombinedSourceParityAdapter,
)


class _BacktestAprioriSourceParityLayoutAdapter(PortfolioBetAdapter):
    """Best-known 13-ticket layout wrapper for the repaired Apriori adapter."""

    strategy_id = f"{BACKTEST_APRIORI_SOURCE_PARITY_ID}_layout"
    parent_strategy_id = BACKTEST_APRIORI_SOURCE_PARITY_ID
    strategy_name = "大樂透 Apriori 關聯規則回測預測器（來源對齊修正版） — 結構版"  # noqa: RUF001
    strategy_version = "v1.0+layout_v1"
    min_history = BigLottoBacktestAprioriSourceParityAdapter.min_history
    supported_lottery_types = (LotteryType.BIG_LOTTO,)
    native_ticket_count = BigLottoBacktestAprioriSourceParityAdapter.native_ticket_count

    def _predict_all(
        self,
        history: tuple[CausalDrawRow, ...],
        lottery_type: LotteryType,
    ) -> tuple[tuple[int, ...], ...]:
        parent_tickets = BigLottoBacktestAprioriSourceParityAdapter()._predict_all(  # pyright: ignore[reportPrivateUsage]
            history,
            lottery_type,
        )
        return remap_to_best_known_layout(parent_tickets, OFFICIAL_ANY_PRIZE)


DESCRIPTORS = (
    StrategyDescriptor(
        strategy_id=BigLottoAntiConsensusSourceParityAdapter.strategy_id,
        lottery_type=LotteryType.BIG_LOTTO,
        display_name=BigLottoAntiConsensusSourceParityAdapter.strategy_name,
        version=BigLottoAntiConsensusSourceParityAdapter.strategy_version,
        ticket_count=BigLottoAntiConsensusSourceParityAdapter.native_ticket_count,
        replay_entry=BigLottoAntiConsensusSourceParityAdapter,
        fingerprint_algorithm="spr3_source_parity",
    ),
    StrategyDescriptor(
        strategy_id=BigLottoBacktestAprioriSourceParityAdapter.strategy_id,
        lottery_type=LotteryType.BIG_LOTTO,
        display_name=BigLottoBacktestAprioriSourceParityAdapter.strategy_name,
        version=BigLottoBacktestAprioriSourceParityAdapter.strategy_version,
        ticket_count=BigLottoBacktestAprioriSourceParityAdapter.native_ticket_count,
        replay_entry=BigLottoBacktestAprioriSourceParityAdapter,
        fingerprint_algorithm="spr3_source_parity",
    ),
    StrategyDescriptor(
        strategy_id=_BacktestAprioriSourceParityLayoutAdapter.strategy_id,
        lottery_type=LotteryType.BIG_LOTTO,
        display_name=_BacktestAprioriSourceParityLayoutAdapter.strategy_name,
        version=_BacktestAprioriSourceParityLayoutAdapter.strategy_version,
        ticket_count=_BacktestAprioriSourceParityLayoutAdapter.native_ticket_count,
        replay_entry=_BacktestAprioriSourceParityLayoutAdapter,
        fingerprint_algorithm="spr3_source_parity",
    ),
    StrategyDescriptor(
        strategy_id=BigLottoFrontendUnifiedEnsembleCombinedSourceParityAdapter.strategy_id,
        lottery_type=LotteryType.BIG_LOTTO,
        display_name=BigLottoFrontendUnifiedEnsembleCombinedSourceParityAdapter.strategy_name,
        version=BigLottoFrontendUnifiedEnsembleCombinedSourceParityAdapter.strategy_version,
        ticket_count=BigLottoFrontendUnifiedEnsembleCombinedSourceParityAdapter.native_ticket_count,
        replay_entry=BigLottoFrontendUnifiedEnsembleCombinedSourceParityAdapter,
        fingerprint_algorithm="spr3_source_parity",
    ),
    StrategyDescriptor(
        strategy_id=BigLottoFrontendAutoOptimizeSourceParityAdapter.strategy_id,
        lottery_type=LotteryType.BIG_LOTTO,
        display_name=BigLottoFrontendAutoOptimizeSourceParityAdapter.strategy_name,
        version=BigLottoFrontendAutoOptimizeSourceParityAdapter.strategy_version,
        ticket_count=BigLottoFrontendAutoOptimizeSourceParityAdapter.native_ticket_count,
        replay_entry=BigLottoFrontendAutoOptimizeSourceParityAdapter,
        fingerprint_algorithm="spr3_source_parity",
    ),
)
