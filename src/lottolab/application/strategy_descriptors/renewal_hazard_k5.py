"""Native Renewal Hazard K5 strategy."""

from lottolab.application.strategy_descriptors import StrategyDescriptor
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.biglotto_causal_renewal_hazard import (
    BigLottoCausalRenewalHazardK5Adapter,
)

DESCRIPTORS = (
    StrategyDescriptor(
        strategy_id="research_causal_renewal_hazard_k5",
        lottery_type=LotteryType.BIG_LOTTO,
        display_name="大樂透 Renewal Hazard K5",
        version="FIXED_DISCRETE_RENEWAL_HAZARD_V1",
        ticket_count=5,
        replay_entry=BigLottoCausalRenewalHazardK5Adapter,
        fingerprint_algorithm="renewal_hazard",
    ),
)
