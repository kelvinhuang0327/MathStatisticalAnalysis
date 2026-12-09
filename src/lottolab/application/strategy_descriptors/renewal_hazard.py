"""Native Renewal Hazard strategy family."""

from lottolab.application.strategy_descriptors import StrategyDescriptor
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.biglotto_causal_renewal_hazard import (
    BigLottoCausalRenewalHazardK2Adapter,
    BigLottoCausalRenewalHazardK3Adapter,
)

DESCRIPTORS = (
    StrategyDescriptor(
        strategy_id="research_causal_renewal_hazard_k2",
        lottery_type=LotteryType.BIG_LOTTO,
        display_name="大樂透 Renewal Hazard K2",
        version="FIXED_DISCRETE_RENEWAL_HAZARD_V1",
        ticket_count=2,
        replay_entry=BigLottoCausalRenewalHazardK2Adapter,
        fingerprint_algorithm="renewal_hazard",
    ),
    StrategyDescriptor(
        strategy_id="research_causal_renewal_hazard_k3",
        lottery_type=LotteryType.BIG_LOTTO,
        display_name="大樂透 Renewal Hazard K3",
        version="FIXED_DISCRETE_RENEWAL_HAZARD_V1",
        ticket_count=3,
        replay_entry=BigLottoCausalRenewalHazardK3Adapter,
        fingerprint_algorithm="renewal_hazard",
    ),
)
