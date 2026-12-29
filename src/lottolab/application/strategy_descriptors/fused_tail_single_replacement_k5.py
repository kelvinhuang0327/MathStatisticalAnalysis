"""K5 Borda ranked-tail single-replacement strategy descriptor."""

from lottolab.application.biglotto_fused_tail_single_replacement_k5 import (
    FusedTailSingleReplacementK5,
)
from lottolab.application.strategy_descriptors import StrategyDescriptor
from lottolab.domain.draws import LotteryType

DESCRIPTORS = (
    StrategyDescriptor(
        strategy_id=FusedTailSingleReplacementK5.strategy_id,
        lottery_type=LotteryType.BIG_LOTTO,
        display_name=FusedTailSingleReplacementK5.strategy_name,
        version=FusedTailSingleReplacementK5.strategy_version,
        ticket_count=FusedTailSingleReplacementK5.native_ticket_count,
        replay_entry=FusedTailSingleReplacementK5,
        fingerprint_algorithm="k5_borda_tail_single_replacement",
    ),
)
