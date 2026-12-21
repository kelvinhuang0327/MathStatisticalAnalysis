"""Matched K5 selection replays with the same warmup and scoring contract."""

from lottolab.application.biglotto_marginal_coverage import (
    FixedLayoutK5,
    LowOverlapK5,
    MarginalCoverageK5,
    UniformCoverageK5,
)
from lottolab.application.strategy_descriptors import StrategyDescriptor
from lottolab.domain.draws import LotteryType

DESCRIPTORS = tuple(
    StrategyDescriptor(
        strategy_id=adapter.strategy_id,
        lottery_type=LotteryType.BIG_LOTTO,
        display_name=adapter.strategy_name,
        version=adapter.strategy_version,
        ticket_count=adapter.native_ticket_count,
        replay_entry=adapter,
        fingerprint_algorithm="marginal_coverage",
    )
    for adapter in (MarginalCoverageK5, UniformCoverageK5, LowOverlapK5, FixedLayoutK5)
)
