"""POWER_LOTTO successor gated on Apriori's complete source history window."""

from __future__ import annotations

# pyright: reportPrivateUsage=false
from lottolab.strategies.adapters.powerlotto_wave1 import P638StrategySpec
from lottolab.strategies.adapters.powerlotto_wave2 import _apriori_ext_4bet_tickets

POWER_APRIORI_EXT_4BET_WARMUP_SUCCESSOR = P638StrategySpec(
    strategy_id="power_apriori_ext_4bet__warmup_successor_v1",
    strategy_version="v1.0",
    native_ticket_count=4,
    min_history=100,
    source_paths=(
        "src/lottolab/strategies/adapters/powerlotto_wave2.py",
        "src/lottolab/strategies/adapters/powerlotto_warmup_successors.py",
    ),
    provenance=(
        "successor_of:power_apriori_ext_4bet@v0.2-p638-wave2; "
        "donor_archive:a867d33c130daa8de00363df5ee52ca926385a8ef2c17f03b161a8b6726adf43; "
        "predictor:powerlotto_wave2._apriori_ext_4bet_tickets; "
        "warmup_gate:SOURCE_MAX_WINDOW_100; "
        "ticket_fidelity:EXACT_PARENT_ALGORITHM_AFTER_WARMUP; "
        "predictive_advantage_claimed:NO"
    ),
    _predictor=_apriori_ext_4bet_tickets,
    source_native_closure_ticket_counts=(3,),
)

GSV2_POWER_STRATEGIES: tuple[P638StrategySpec, ...] = (
    POWER_APRIORI_EXT_4BET_WARMUP_SUCCESSOR,
)

__all__ = ["GSV2_POWER_STRATEGIES", "POWER_APRIORI_EXT_4BET_WARMUP_SUCCESSOR"]
