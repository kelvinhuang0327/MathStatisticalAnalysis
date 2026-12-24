"""BHY1 expanding-history BOCPD and Hypergeometric strategies."""

from lottolab.application.strategy_descriptors import StrategyDescriptor
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.biglotto_bocpd_conditional_portfolio import (
    BigLottoBocpdConditionalPortfolioK2Adapter,
    BigLottoBocpdConditionalPortfolioK3Adapter,
)
from lottolab.strategies.adapters.biglotto_causal_hypergeometric_transition import (
    BigLottoHypergeometricStructureK2Adapter,
    BigLottoHypergeometricStructureK3Adapter,
    BigLottoHypergeometricTransitionK2Adapter,
    BigLottoHypergeometricTransitionK3Adapter,
)

_ADAPTERS = (
    BigLottoBocpdConditionalPortfolioK2Adapter,
    BigLottoBocpdConditionalPortfolioK3Adapter,
    BigLottoHypergeometricTransitionK2Adapter,
    BigLottoHypergeometricTransitionK3Adapter,
    BigLottoHypergeometricStructureK2Adapter,
    BigLottoHypergeometricStructureK3Adapter,
)

DESCRIPTORS = tuple(
    StrategyDescriptor(
        strategy_id=adapter.strategy_id,
        lottery_type=LotteryType.BIG_LOTTO,
        display_name=adapter.strategy_name,
        version=adapter.strategy_version,
        ticket_count=adapter.native_ticket_count,
        replay_entry=adapter,
        fingerprint_algorithm="bhy1",
    )
    for adapter in _ADAPTERS
)
