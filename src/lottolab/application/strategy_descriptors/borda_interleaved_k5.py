"""Explicit K5 research portfolio with fixed Borda and interleaved blocks."""

from lottolab.application.biglotto_borda_interleaved_k5 import BordaInterleavedTailK5
from lottolab.application.strategy_descriptors import StrategyDescriptor
from lottolab.domain.draws import LotteryType

DESCRIPTORS = (
    StrategyDescriptor(
        strategy_id=BordaInterleavedTailK5.strategy_id,
        lottery_type=LotteryType.BIG_LOTTO,
        display_name=BordaInterleavedTailK5.strategy_name,
        version=BordaInterleavedTailK5.strategy_version,
        ticket_count=BordaInterleavedTailK5.native_ticket_count,
        replay_entry=BordaInterleavedTailK5,
        fingerprint_algorithm="k5_borda_interleaved",
    ),
)
