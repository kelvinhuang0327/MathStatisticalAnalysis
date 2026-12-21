"""Matched Big Lotto K5 coverage strategies over ranked pools of several widths."""

from lottolab.application.biglotto_marginal_coverage import (
    FixedLayoutK5,
    LowOverlapK5,
    MarginalCoverageK5,
    UniformCoverageK5,
)
from lottolab.application.biglotto_wide_marginal_coverage import (
    POOL_WIDTHS,
    FixedDisjointK5,
    UniformPool10K5,
    UniformPool12K5,
    UniformPool14K5,
    UniformPool15K5,
    WeightedPool10K5,
    WeightedPool12K5,
    WeightedPool14K5,
    WeightedPool15K5,
)
from lottolab.application.strategy_descriptors import StrategyDescriptor
from lottolab.domain.draws import LotteryType

_ADAPTERS = (
    MarginalCoverageK5,
    UniformCoverageK5,
    LowOverlapK5,
    FixedLayoutK5,
    WeightedPool10K5,
    UniformPool10K5,
    WeightedPool12K5,
    UniformPool12K5,
    WeightedPool14K5,
    UniformPool14K5,
    WeightedPool15K5,
    UniformPool15K5,
    FixedDisjointK5,
)

assert POOL_WIDTHS == (10, 12, 14, 15)

DESCRIPTORS = tuple(
    StrategyDescriptor(
        strategy_id=adapter.strategy_id,
        lottery_type=LotteryType.BIG_LOTTO,
        display_name=adapter.strategy_name,
        version=adapter.strategy_version,
        ticket_count=adapter.native_ticket_count,
        replay_entry=adapter,
        fingerprint_algorithm=(
            "marginal_coverage"
            if adapter in (MarginalCoverageK5, UniformCoverageK5, LowOverlapK5, FixedLayoutK5)
            else "marginal_coverage_wide"
        ),
    )
    for adapter in _ADAPTERS
)
