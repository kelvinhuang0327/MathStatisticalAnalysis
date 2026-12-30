"""Exact native Replay Backfill bindings shared by inventory and CLI."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import hashlib
import inspect
import random
from collections.abc import Callable
from dataclasses import asdict, replace
from importlib.metadata import version as distribution_version
from pathlib import Path
from typing import Any, Literal, cast

from lottolab.application.biglotto_borda_interleaved_k5 import BordaInterleavedTailK5
from lottolab.application.biglotto_consensus_k5 import (
    ConsensusAscendingSupplementK5,
    ConsensusRankedSupplementK5,
)
from lottolab.application.biglotto_cross_k5 import WeightedRankedSupplementK5
from lottolab.application.biglotto_front12_k5 import FrontTwoPartitionK5
from lottolab.application.biglotto_layout_replay import (
    LAYOUT_ADAPTER_TYPES,
    BigLottoLayoutAdapter,
)
from lottolab.application.biglotto_ledger_layout_variants import (
    add_ledger_layout_variants,
)
from lottolab.application.biglotto_rank30_k5 import Rank30K5, Rank30SerpentineK5
from lottolab.application.biglotto_selection_layout import (
    MAX_LAYOUT_TICKETS,
    BigLottoSelectionLayout,
)
from lottolab.application.biglotto_source_order_v1 import (
    SOURCE_ORDER_V1_PARENT_IDS,
    source_order_v1_adapter,
    source_order_v1_native_replay,
)
from lottolab.application.biglotto_structural_variants import STRUCTURAL_SUFFIX
from lottolab.application.biglotto_swap_k5 import (
    ExchangeUniformPool14K5,
    ExchangeUniformPool15K5,
    ExchangeWeightedPool14K5,
    ExchangeWeightedPool15K5,
)
from lottolab.application.biglotto_tail_blocks_k5 import InterleavedRank30TailK5
from lottolab.application.fixed_layout_flr2_registration import fixed_layout_flr2_bindings
from lottolab.application.fixed_layout_flr3_registration import fixed_layout_flr3_bindings
from lottolab.application.fixed_layout_flr5_registration import fixed_layout_flr5_bindings
from lottolab.application.fixed_layout_flr6_registration import fixed_layout_flr6_bindings
from lottolab.application.fixed_layout_reference_registration import (
    FixedLayoutReferenceImplementation,
    fixed_layout_reference_bindings,
)
from lottolab.application.fixed_layout_reference_replay import (
    fixed_best_known_layout_reference_bindings,
)
from lottolab.application.historical_replay_adapters import (
    NativeReplayStrategyImplementation,
    ReplayStrategyBinding,
    ReplayStrategyImplementation,
    binding_from_implementation,
    binding_from_p638_spec,
    t539_replay_bindings,
)
from lottolab.application.native_source_replay import NativeSourceReplay, native_source_bindings
from lottolab.application.other_lottery_layout_replay import (
    power_layout_bindings,
    power_layout_spec,
    t539_layout_bindings,
)
from lottolab.application.powerlotto_source_fft_layout import (
    powerlotto_source_fft_layout_bindings,
)
from lottolab.application.seeded_single_replay import SEED_CONTRACT, SeededSingleTicketReplay
from lottolab.application.selection_ledger_replay import (
    CAUSALITY_REJECTED,
    SelectionLedgerReplay,
    ledger_specs,
    selection_ledger_bindings,
)
from lottolab.application.spr4_power_layout import spr4_power_binding, spr4_power_layout_spec
from lottolab.application.strategy_descriptors import strategy_descriptors
from lottolab.application.t539_source_parity_registration import (
    t539_source_parity_bindings,
    t539_source_parity_layout_bindings,
)
from lottolab.application.use_cases.generate_bet import (
    instantiate_adapter,
    instantiate_portfolio_adapter,
)
from lottolab.application.use_cases.replay_backfill import JsonObject, identity
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayBehavior, ReplayStrategy
from lottolab.domain.strategies import ResponseShape
from lottolab.strategies.adapters.base import BetAdapter, CausalDrawRow, PortfolioBetAdapter
from lottolab.strategies.adapters.biglotto_batch16 import _EvolutionEngine
from lottolab.strategies.adapters.biglotto_causal_weighted_subset_odds import (
    BigLottoCausalWeightedSubsetOddsK2Adapter,
    BigLottoCausalWeightedSubsetOddsK3Adapter,
)
from lottolab.strategies.adapters.biglotto_conditional_te import (
    BigLottoConditionalTEK2Adapter,
    BigLottoConditionalTEK3Adapter,
    BigLottoConditionalTEK5Adapter,
)
from lottolab.strategies.adapters.biglotto_disjoint_repair import (
    DISJOINT_REPAIR_ADAPTER_TYPES,
    BigLottoAprioriDisjointRepairAdapter,
    BigLottoSevenBetClusterDisjointRepairAdapter,
    _BigLottoDisjointRepairAdapter,
)
from lottolab.strategies.adapters.biglotto_evolution_bounded import BigLottoBoundedEvolutionAdapter
from lottolab.strategies.adapters.biglotto_evolution_causal import BigLottoCausalEvolutionAdapter
from lottolab.strategies.adapters.biglotto_evolution_strict import BigLottoStrictEvolutionAdapter
from lottolab.strategies.adapters.biglotto_quick_ml_pattern_bounds import (
    BigLottoQuickMlPatternBoundsAdapter,
)
from lottolab.strategies.adapters.biglotto_quickml_corrected_successor import (
    BigLottoQuickMlCorrectedSuccessorAdapter,
)
from lottolab.strategies.adapters.biglotto_quickml_corrected_successor_v2 import (
    BigLottoQuickMlCorrectedSuccessorV2Adapter,
)
from lottolab.strategies.adapters.biglotto_wave12 import _quick_ml_hybrid
from lottolab.strategies.adapters.powerlotto_source_fft import SOURCE_FFT_STRATEGIES
from lottolab.strategies.adapters.powerlotto_source_v1 import SOURCE_V1_STRATEGIES
from lottolab.strategies.adapters.powerlotto_spr4_source_parity import SPR4_SOURCE_STRATEGIES
from lottolab.strategies.adapters.powerlotto_warmup_successors import GSV2_POWER_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave1 import WAVE1_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave2 import WAVE2_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave3 import WAVE3_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave4 import WAVE4_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave5 import WAVE5_STRATEGIES
from lottolab.strategies.adapters.powerlotto_wave6 import WAVE6_STRATEGIES
from lottolab.strategies.catalog import production_catalog
from lottolab.strategies.executable_registry import ExecutableRegistry

CONDITIONAL_TE_ADAPTERS_BY_K = {
    2: BigLottoConditionalTEK2Adapter,
    3: BigLottoConditionalTEK3Adapter,
    5: BigLottoConditionalTEK5Adapter,
}
SELECTION_LAYOUT_EXCLUDED_STRATEGY_IDS = frozenset(
    implementation_type.strategy_id
    for implementation_type in (
        Rank30K5,
        Rank30SerpentineK5,
        WeightedRankedSupplementK5,
        FrontTwoPartitionK5,
        ExchangeWeightedPool14K5,
        ExchangeUniformPool14K5,
        ExchangeWeightedPool15K5,
        ExchangeUniformPool15K5,
        ConsensusAscendingSupplementK5,
        ConsensusRankedSupplementK5,
        InterleavedRank30TailK5,
        BordaInterleavedTailK5,
    )
)


class _ReplayAprioriDisjointRepairAdapter(BigLottoAprioriDisjointRepairAdapter):
    """Replay eligibility for the Apriori parent's earliest causal failures."""

    min_history = 9


class _ReplaySevenBetClusterDisjointRepairAdapter(BigLottoSevenBetClusterDisjointRepairAdapter):
    """Replay eligibility for the seven-bet parent's earliest causal failures."""

    min_history = 3


_REPLAY_DISJOINT_OVERRIDES: dict[
    type[_BigLottoDisjointRepairAdapter], type[_BigLottoDisjointRepairAdapter]
] = {
    BigLottoAprioriDisjointRepairAdapter: _ReplayAprioriDisjointRepairAdapter,
    BigLottoSevenBetClusterDisjointRepairAdapter: _ReplaySevenBetClusterDisjointRepairAdapter,
}
_LAYOUT_SOURCES = (
    "src/lottolab/application/biglotto_structural_variants.py",
    "src/lottolab/application/biglotto_layout_catalog.py",
    "src/lottolab/application/biglotto_best_layout.py",
    "src/lottolab/application/biglotto_searched_layouts.py",
    "src/lottolab/application/b649_sealed_geometry_portfolio.py",
)
_NATIVE_FINGERPRINT_ALGORITHM_SOURCES: dict[str, tuple[str, ...]] = {
    "bhy1": (
        "src/lottolab/strategies/adapters/biglotto_bocpd_conditional_portfolio.py",
        "src/lottolab/strategies/adapters/biglotto_causal_hypergeometric_transition.py",
    ),
    "ehg4": (
        "src/lottolab/application/biglotto_eh_k5_gates.py",
        "src/lottolab/strategies/adapters/biglotto_wave7.py",
        "src/lottolab/strategies/adapters/biglotto_wave1.py",
    ),
    "renewal_hazard": ("src/lottolab/strategies/adapters/biglotto_causal_renewal_hazard.py",),
    "conditional_te": ("src/lottolab/strategies/adapters/biglotto_conditional_te.py",),
    "marginal_coverage": (
        "src/lottolab/application/biglotto_marginal_coverage.py",
        "src/lottolab/application/biglotto_best_layout.py",
        "src/lottolab/domain/era_scorer.py",
        "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
        "src/lottolab/research/biglotto_multi_ticket_constructors_r1.py",
    ),
    "marginal_coverage_wide": (
        "src/lottolab/application/biglotto_wide_marginal_coverage.py",
        "src/lottolab/application/biglotto_best_layout.py",
        "src/lottolab/domain/era_scorer.py",
        "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
    ),
    "weighted_subset": (
        "src/lottolab/strategies/adapters/biglotto_causal_weighted_subset_odds.py",
    ),
    "layout": (
        "src/lottolab/application/biglotto_layout_replay.py",
        *_LAYOUT_SOURCES,
    ),
    "fixed_reference": (
        "src/lottolab/application/fixed_layout_flr6_r3_control_registration.py",
        "src/lottolab/application/strategy_descriptors/flr6_r3_controls.py",
        "src/lottolab/strategies/adapters/base.py",
    ),
    "rank30": (
        "src/lottolab/application/biglotto_rank30_k5.py",
        "src/lottolab/strategies/adapters/base.py",
        "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
    ),
    "k5_cross": (
        "src/lottolab/application/biglotto_cross_k5.py",
        "src/lottolab/application/biglotto_wide_marginal_coverage.py",
        "src/lottolab/application/biglotto_marginal_coverage.py",
        "src/lottolab/application/biglotto_best_layout.py",
        "src/lottolab/domain/era_scorer.py",
        "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
        "src/lottolab/strategies/adapters/base.py",
    ),
    "k5_front12": (
        "src/lottolab/application/biglotto_front12_k5.py",
        "src/lottolab/application/biglotto_selection_layout.py",
        "src/lottolab/application/historical_replay_adapters.py",
        "src/lottolab/application/biglotto_layout_catalog.py",
        "src/lottolab/application/biglotto_structural_variants.py",
        "src/lottolab/application/biglotto_searched_layouts.py",
        "src/lottolab/application/b649_sealed_geometry_portfolio.py",
        "src/lottolab/application/biglotto_wide_marginal_coverage.py",
        "src/lottolab/application/biglotto_marginal_coverage.py",
        "src/lottolab/application/biglotto_best_layout.py",
        "src/lottolab/domain/era_scorer.py",
        "src/lottolab/domain/historical_replay.py",
        "src/lottolab/research/b649_official_any_prize_exact.py",
        "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
        "src/lottolab/strategies/adapters/base.py",
    ),
    "single_exchange": (
        "src/lottolab/application/biglotto_swap_k5.py",
        "src/lottolab/application/biglotto_wide_marginal_coverage.py",
        "src/lottolab/application/biglotto_best_layout.py",
        "src/lottolab/domain/era_scorer.py",
        "src/lottolab/strategies/adapters/base.py",
        "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
    ),
    "k5_consensus": (
        "src/lottolab/application/biglotto_consensus_k5.py",
        "src/lottolab/application/biglotto_cross_k5.py",
        "src/lottolab/application/biglotto_wide_marginal_coverage.py",
        "src/lottolab/application/biglotto_marginal_coverage.py",
        "src/lottolab/application/biglotto_best_layout.py",
        "src/lottolab/domain/era_scorer.py",
        "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
        "src/lottolab/strategies/adapters/base.py",
    ),
    "rank30_interleaved_tail": (
        "src/lottolab/application/biglotto_tail_blocks_k5.py",
        "src/lottolab/application/biglotto_rank30_k5.py",
        "src/lottolab/research/biglotto_conditional_cooccurrence_multi_ticket_candidate_batch_r1.py",
        "src/lottolab/strategies/adapters/base.py",
    ),
    "disjoint_repair": (
        "src/lottolab/strategies/adapters/biglotto_disjoint_repair.py",
        "src/lottolab/strategies/adapters/biglotto_apriori.py",
        "src/lottolab/strategies/adapters/biglotto_wave1.py",
        "src/lottolab/strategies/adapters/biglotto_wave2.py",
        "src/lottolab/strategies/adapters/biglotto_wave5.py",
        "src/lottolab/strategies/adapters/biglotto_wave7.py",
        "src/lottolab/strategies/adapters/biglotto_wave12.py",
        "src/lottolab/strategies/adapters/biglotto_wave14.py",
    ),
}
_NATIVE_FINGERPRINT_ALGORITHM_SOURCES["k5_borda_interleaved"] = (
    "src/lottolab/application/biglotto_borda_interleaved_k5.py",
    *_NATIVE_FINGERPRINT_ALGORITHM_SOURCES["k5_consensus"],
    "src/lottolab/application/biglotto_tail_blocks_k5.py",
    "src/lottolab/application/biglotto_rank30_k5.py",
)
_NATIVE_FINGERPRINT_ALGORITHM_SOURCES["k5_switch_r9"] = (
    "src/lottolab/strategies/adapters/biglotto_switch_r9.py",
    "src/lottolab/strategies/adapters/biglotto_orthogonal_5bet.py",
    "src/lottolab/strategies/adapters/biglotto_composite_quick_predict_5bet.py",
    "src/lottolab/strategies/adapters/base.py",
    "src/lottolab/domain/prize_evaluation.py",
    "src/lottolab/domain/era_scorer.py",
    "src/lottolab/application/historical_replay_adapters.py",
)
_NATIVE_FINGERPRINT_ALGORITHM_SOURCES["spr3_source_parity"] = (
    "src/lottolab/strategies/adapters/biglotto_spr3_source_parity.py",
    "src/lottolab/application/strategy_descriptors/spr3_source_parity.py",
    "src/lottolab/strategies/adapters/biglotto_batch16.py",
    "src/lottolab/strategies/adapters/biglotto_anti_consensus.py",
    "src/lottolab/strategies/adapters/biglotto_frontend_auto_optimize.py",
    "src/lottolab/strategies/adapters/biglotto_frontend_collaborative.py",
    "src/lottolab/strategies/adapters/biglotto_frontend_ml.py",
    "src/lottolab/strategies/adapters/base.py",
    *_LAYOUT_SOURCES,
)
_NATIVE_FINGERPRINT_ALGORITHM_SOURCES["spr4_source_parity"] = (
    "src/lottolab/application/strategy_descriptors/spr4_source_parity.py",
    "src/lottolab/strategies/adapters/biglotto_spr4_source_parity.py",
    "src/lottolab/strategies/adapters/daily539_spr4_source_parity.py",
    "src/lottolab/strategies/adapters/cross_lottery_spr4_mwsc.py",
    "src/lottolab/strategies/adapters/powerlotto_biglotto_core.py",
    "src/lottolab/strategies/adapters/powerlotto_wave1.py",
    "src/lottolab/strategies/adapters/biglotto_wave3.py",
    "src/lottolab/strategies/adapters/biglotto_wave4.py",
    "src/lottolab/strategies/adapters/base.py",
    "src/lottolab/application/spr4_preserve_numbers_layout.py",
    "src/lottolab/strategies/adapters/spr4_preserve_numbers_layout.py",
    "src/lottolab/application/t539_structural_variants.py",
    "src/lottolab/application/t539_best_layout.py",
    "src/lottolab/application/other_lottery_layout_search.py",
)


# These aliases preserve fingerprints already stored in replay cells.  A key is
# the new behavior-only digest (algorithm source plus strategy identity/parameters
# and runtime dependencies), never a descriptor or registration source.  If any
# behavior source or parameter changes, the digest misses and the new digest is used.
# Additive successor classes share legacy adapter modules. Their parent identities
# retain their pinned pre-successor fingerprints despite the module source hash changing.
_PRESERVED_ADDITIVE_PARENT_FINGERPRINTS = {
    "legacy_biglotto__covering_strategy_research__214ecc206fc9": (
        "01462efe88f6c8f874466ef307f968016b6717610f66ad21ffd82fc66ab3b5fd"
    ),
    "legacy_biglotto__backtest_sum_constraint__acb3b118300d": (
        "ed9464715f8b435fae18643985f6cd9862a70fa07f1ccf092201a17dfaee3ee5"
    ),
    "legacy_biglotto__covering_strategy_research__214ecc206fc9_layout": (
        "852d1667bf9d52ab9cba007ef659fa737bcb105d967a5e7bd86a650409b0c0f9"
    ),
    "legacy_biglotto__backtest_sum_constraint__acb3b118300d_layout": (
        "c671a251ed53efcdb5ea8148af3fd9635b907c7144cc5bd621af5bbb5f180318"
    ),
}


_NATIVE_LEGACY_FINGERPRINT_ALIASES: dict[tuple[str, str, str], str] = {
    (
        "legacy_biglotto__high_prize_trend_optimizer__0fc72409150e__disjoint_repair_v1",
        "v1",
        "6cdd0507c63c3dee48988de194c9bc560255cf1e36ec68f6a31189c75b088b89",
    ): "9f6cfdb468ca6de19de8ba71e181fb214d4d2e73ceae84e0454044ef9c9f0b0a",
    (
        "legacy_biglotto__predict_biglotto_115000002_zone_balance__8febca575f5d__disjoint_repair_v1",
        "v1",
        "0ce8e8f088b4ace9f7cd6010a501aa517ed9aa4483d4e3c4c92c2c77e9e8f967",
    ): "b3f56013d37823fc65eb8ae5e910a57776f27745c6e01cd79019b1af6a2f69c8",
    (
        "legacy_biglotto__predict_biglotto_7bets_cluster__8f55b5d94669__disjoint_repair_v1",
        "v1",
        "8b2c99cf4cf5685d84c582b90adef9bc813ef587e177840a5253715573a8c107",
    ): "66fcd076064ea16dcc662d61939ec674d7595a83c827105ffd02d72e6b2d7471",
    (
        "legacy_biglotto__predict_biglotto_apriori__cda690ae84c2__disjoint_repair_v1",
        "v1",
        "81823f0ca512db62f6c617c7a8984a4bd0d1be8aef430f2ec86091071535d06e",
    ): "0ddb51c982ad58818251f67515acb2506db33716af6be87903596ce553c7f8a4",
    (
        "legacy_biglotto__predict_biglotto_echo_phase2__51c44b5c13d4__disjoint_repair_v1",
        "v1",
        "5ff26eaefb42faf6b57869d401dc8f6a4df7537c518c6ab996a524592d108ecd",
    ): "c4d2def95c7b9607803913117f55e3728bf34018cdceae88cc6c7884c846abbf",
    (
        "legacy_biglotto__predict_biglotto_elite7__eb46a9856446__disjoint_repair_v1",
        "v1",
        "03da5e55b09ff9f73f56efbfb9a9972cf54eefcf6f053dedb3fe9c2141596cbf",
    ): "cbf7f94887d0695f3383b0889f794494a9f9c5b93ecb7019b59fb37ae729d2b3",
    (
        "legacy_biglotto__social_wisdom_predictor__a00829b5d875__disjoint_repair_v1",
        "v1",
        "c9db7cb0a88a723a32c9e048d4a34249ac555ca0857dd3d1a7947dc12a17b2ed",
    ): "3f80bc3ee8f900e8fefad1106a57122d9f4f0dcc262ebd7f04ed3053ce4f87c8",
    (
        "legacy_biglotto__test_pce__9c0cf22b4217__disjoint_repair_v1",
        "v1",
        "23aabfed449d0e75244cb793853001ee2a49e71a99cfcf7b5b4e7075365aec73",
    ): "64d7e0ea39c9866c71e4abe7308fc3ae7f7e1d36791d3d5a97972340a08b3e89",
    (
        "research_causal_renewal_hazard_k2",
        "FIXED_DISCRETE_RENEWAL_HAZARD_V1",
        "80f509f9d5862c300380bcb117ef1a3422e3c84866a19dd2a7dd9fa73c420b48",
    ): "a9544919f0bfcca908f1f0973b5545aabf934e1e213a8a84f8644d1a56729b2c",
    (
        "research_causal_renewal_hazard_k3",
        "FIXED_DISCRETE_RENEWAL_HAZARD_V1",
        "c0ca782aafc28e8dad57e4fedc4736cc1858c80a675d0e58acb52196ab160291",
    ): "b6fcbd7a9937328f815b55932ab4dda1341f05f62fcdf90b9358aa87e6d4dc7f",
    (
        "research_causal_renewal_hazard_k5",
        "FIXED_DISCRETE_RENEWAL_HAZARD_V1",
        "1705bb2f617146f0cd608ee1120fd1475d442e5a7bb7f73f7a7c998635d35806",
    ): "c12ccb6d5731fdfb2bb9a689bf727b95a600e803403a62cccea3116d1c51faa3",
    (
        "research_causal_weighted_subset_odds_k2",
        "CAUSAL_WEIGHTED_SUBSET_ODDS_V1_1.0.0",
        "215aff152f5eb0321997a6d01cd37be742636fea6b4d1c9f5f43f81c0565cd0d",
    ): "c35dbb0d56f7db7576e0e465e34951701262ea034fdd22c4583f7f167535057c",
    (
        "research_causal_weighted_subset_odds_k3",
        "CAUSAL_WEIGHTED_SUBSET_ODDS_V1_1.0.0",
        "eff826bf49f6e2a4f92b8b6cd833aef34f381d1a67d4a37995930fd4d1d1ddfe",
    ): "7dc7748e439c38fd765c8b65308a5f2ecaed59374de6a36e83e4ae96b13a513d",
    (
        "research_conditional_transfer_entropy_k2",
        "EH02_V1",
        "e6c09c119a4a72bc038a501bea9b037dbc5d8ab203c2d7391b3843ccf7e082c1",
    ): "8e9424d1ed371bcb3c1ca978a6c95bfadceb4704a37040d674d2640a6d4d03a7",
    (
        "research_conditional_transfer_entropy_k3",
        "EH02_V1",
        "8c34011348aacd736cfbb8477c31a235479b06194cb5a6520cf025ff8614b86e",
    ): "a6b55d1dbda54e2fcf57e734f99c8fefcdafbc19051ef28613f88c5368492dcc",
    (
        "research_conditional_transfer_entropy_k5",
        "EH02_V1",
        "6ff1e13a23618a9ad1c5ad67090f6bd914a477bc9f7212550d1cd0d3e60102d8",
    ): "f76d0b86b837e93f0b495937750726fa63461810bd88764da0fee9ae3afc95b3",
}


def _native_implementation_fingerprint(
    implementation: NativeReplayStrategyImplementation,
    *,
    algorithm: Literal[
        "renewal_hazard",
        "conditional_te",
        "weighted_subset",
        "disjoint_repair",
        "marginal_coverage",
        "marginal_coverage_wide",
        "rank30",
        "single_exchange",
        "k5_cross",
        "k5_front12",
        "k5_consensus",
        "rank30_interleaved_tail",
        "k5_borda_interleaved",
        "layout",
        "bhy1",
        "ehg4",
        "k5_switch_r9",
        "fixed_reference",
        "spr3_source_parity",
        "spr4_source_parity",
    ],
) -> tuple[str, dict[str, str], dict[str, str]]:
    """Fingerprint one exact adapter against its native Replay contracts."""

    try:
        algorithm_sources = _NATIVE_FINGERPRINT_ALGORITHM_SOURCES[algorithm]
    except KeyError as exc:
        raise ValueError(f"unsupported native fingerprint algorithm: {algorithm}") from exc

    project_root = Path(__file__).resolve().parents[3]
    if isinstance(implementation, BigLottoLayoutAdapter):
        parent_file = inspect.getsourcefile(implementation.parent_adapter_type)
        if parent_file is None:
            raise ValueError("layout parent adapter source is unavailable")
        algorithm_sources = (*algorithm_sources, str(Path(parent_file).relative_to(project_root)))
    source_hashes: dict[str, str] = {}
    for relative_path in algorithm_sources:
        source_path = project_root / relative_path
        if not source_path.is_file():
            raise ValueError(
                f"native implementation fingerprint source is unavailable: {relative_path}"
            )
        source_hashes[relative_path] = hashlib.sha256(source_path.read_bytes()).hexdigest()

    runtime_dependencies = (
        {"numpy": distribution_version("numpy")}
        if algorithm
        in {
            "conditional_te",
            "marginal_coverage",
            "marginal_coverage_wide",
            "single_exchange",
            "k5_borda_interleaved",
            "ehg4",
        }
        else {}
    )
    strategy = {
        "contract": "NATIVE_STRATEGY_BEHAVIOR_FINGERPRINT_V1",
        "algorithm": algorithm,
        "strategy_id": implementation.strategy_id,
        "strategy_version": implementation.strategy_version,
        "native_ticket_count": implementation.native_ticket_count,
        "min_history": implementation.min_history,
        "behavior": ReplayBehavior.DETERMINISTIC.value,
        "source_sha256": source_hashes,
        "runtime_dependencies": runtime_dependencies,
    }
    behavior_fingerprint = identity(strategy)
    fingerprint = _NATIVE_LEGACY_FINGERPRINT_ALIASES.get(
        (implementation.strategy_id, implementation.strategy_version, behavior_fingerprint),
        behavior_fingerprint,
    )
    return fingerprint, source_hashes, runtime_dependencies


def native_strategy_inventory(
    lottery_type: LotteryType,
    *,
    include_explicit_k5_research: bool = False,
) -> tuple[tuple[ReplayStrategyBinding, ...], JsonObject]:
    """Account for every current catalog identity and every native replay binding.

    Explicit K5 research portfolios are opt-in so legacy layout catalogs keep
    their frozen parent population. Backfill and replay registry callers pass
    ``include_explicit_k5_research=True`` to expose those executable IDs
    and the selection-only ledger bindings without changing layout parents.

    P638's complete replay specs retain genuine second-zone history. A catalog
    bridge which only emits a first-zone ticket is explicitly excluded unless
    an existing complete native spec supplies that same identity/version.
    """
    catalog = production_catalog()
    registry = ExecutableRegistry(catalog)
    bindings: dict[str, ReplayStrategyBinding] = {}
    accounts: JsonObject = {}
    fingerprint_sources_by_strategy: dict[str, dict[str, str]] = {}
    fingerprint_dependencies_by_strategy: dict[str, dict[str, str]] = {}
    if lottery_type is LotteryType.BIG_LOTTO:
        for adapter_type in (
            BigLottoCausalWeightedSubsetOddsK2Adapter,
            BigLottoCausalWeightedSubsetOddsK3Adapter,
        ):
            weighted_implementation = adapter_type()
            fingerprint, source_hashes, weighted_dependencies = _native_implementation_fingerprint(
                weighted_implementation, algorithm="weighted_subset"
            )
            weighted_binding = binding_from_implementation(
                weighted_implementation,
                behavior=ReplayBehavior.DETERMINISTIC,
                fingerprint=fingerprint,
            )
            weighted_id = weighted_binding.strategy.strategy_id
            if weighted_id in bindings:
                raise ValueError(f"duplicate native BIG_LOTTO strategy id: {weighted_id}")
            bindings[weighted_id] = weighted_binding
            fingerprint_sources_by_strategy[weighted_id] = source_hashes
            fingerprint_dependencies_by_strategy[weighted_id] = weighted_dependencies
        implementation = BigLottoQuickMlPatternBoundsAdapter()
        candidate_source = inspect.getsourcefile(type(implementation))
        successor_source = inspect.getsourcefile(BigLottoQuickMlCorrectedSuccessorAdapter)
        hybrid_source = inspect.getsourcefile(_quick_ml_hybrid)
        if candidate_source is None or successor_source is None or hybrid_source is None:
            raise ValueError("Quick ML candidate dependency source is unavailable")
        # The replay was produced before the lint-only marker was added. Strip
        # that marker so its source identity remains stable across this edit.
        candidate_bytes = Path(candidate_source).read_bytes().replace(b"  # noqa: RUF001", b"")
        fingerprint = identity(
            {
                "candidate_adapter_sha256": hashlib.sha256(candidate_bytes).hexdigest(),
                "successor_sha256": hashlib.sha256(Path(successor_source).read_bytes()).hexdigest(),
                "wave12_sha256": hashlib.sha256(Path(hybrid_source).read_bytes()).hexdigest(),
            }
        )
        binding = binding_from_implementation(implementation, fingerprint=fingerprint)
        bindings[binding.strategy.strategy_id] = binding

        successor_v2 = BigLottoQuickMlCorrectedSuccessorV2Adapter()
        successor_v2_source = inspect.getsourcefile(type(successor_v2))
        if successor_v2_source is None:
            raise ValueError("Quick ML v2 successor dependency source is unavailable")
        successor_v2_fingerprint = identity(
            {
                "successor_v2_sha256": hashlib.sha256(
                    Path(successor_v2_source).read_bytes()
                ).hexdigest(),
                "successor_advanced_source_sha256": hashlib.sha256(
                    Path(successor_source).read_bytes()
                ).hexdigest(),
                "wave12_helper_source_sha256": hashlib.sha256(
                    Path(hybrid_source).read_bytes()
                ).hexdigest(),
            }
        )
        successor_v2_binding = binding_from_implementation(
            successor_v2,
            fingerprint=successor_v2_fingerprint,
        )
        successor_v2_id = successor_v2_binding.strategy.strategy_id
        if successor_v2_id in bindings:
            raise ValueError(f"duplicate native BIG_LOTTO strategy id: {successor_v2_id}")
        bindings[successor_v2_id] = successor_v2_binding
        for ticket_count, adapter_type in sorted(CONDITIONAL_TE_ADAPTERS_BY_K.items()):
            te_implementation = adapter_type()
            if te_implementation.native_ticket_count != ticket_count:
                raise ValueError("Conditional TE adapter K does not match its inventory key")
            fingerprint, source_hashes, runtime_dependencies = _native_implementation_fingerprint(
                te_implementation,
                algorithm="conditional_te",
            )
            te_binding = binding_from_implementation(
                te_implementation,
                behavior=ReplayBehavior.DETERMINISTIC,
                fingerprint=fingerprint,
            )
            if te_binding.strategy.strategy_id in bindings:
                raise ValueError(
                    f"duplicate native BIG_LOTTO strategy id: {te_binding.strategy.strategy_id}"
                )
            bindings[te_binding.strategy.strategy_id] = te_binding
            fingerprint_sources_by_strategy[te_binding.strategy.strategy_id] = source_hashes
            fingerprint_dependencies_by_strategy[te_binding.strategy.strategy_id] = (
                runtime_dependencies
            )
        for layout_type in LAYOUT_ADAPTER_TYPES:
            # Keep the larger ranked-prize wrappers and their fingerprints intact.
            if layout_type.native_ticket_count <= MAX_LAYOUT_TICKETS:
                continue
            layout = layout_type()
            fingerprint, source_hashes, runtime_dependencies = _native_implementation_fingerprint(
                layout, algorithm="layout"
            )
            layout_binding = binding_from_implementation(layout, fingerprint=fingerprint)
            layout_id = layout_binding.strategy.strategy_id
            if layout_id in bindings:
                raise ValueError(f"duplicate native BIG_LOTTO strategy id: {layout_id}")
            bindings[layout_id] = layout_binding
            fingerprint_sources_by_strategy[layout_id] = source_hashes
            fingerprint_dependencies_by_strategy[layout_id] = runtime_dependencies
        for repair_adapter_type in DISJOINT_REPAIR_ADAPTER_TYPES:
            repair_implementation = _REPLAY_DISJOINT_OVERRIDES.get(
                repair_adapter_type, repair_adapter_type
            )()
            fingerprint, source_hashes, runtime_dependencies = _native_implementation_fingerprint(
                repair_implementation,
                algorithm="disjoint_repair",
            )
            repair_binding = binding_from_implementation(
                repair_implementation,
                behavior=ReplayBehavior.DETERMINISTIC,
                fingerprint=fingerprint,
            )
            repair_id = repair_binding.strategy.strategy_id
            if repair_id in bindings:
                raise ValueError(f"duplicate native BIG_LOTTO strategy id: {repair_id}")
            bindings[repair_id] = repair_binding
            fingerprint_sources_by_strategy[repair_id] = source_hashes
            fingerprint_dependencies_by_strategy[repair_id] = runtime_dependencies
        if include_explicit_k5_research:
            research_implementations: tuple[
                tuple[
                    type[Any],
                    Literal[
                        "rank30",
                        "single_exchange",
                        "k5_cross",
                        "k5_front12",
                        "k5_consensus",
                        "rank30_interleaved_tail",
                    ],
                ],
                ...,
            ] = (
                (Rank30K5, "rank30"),
                (Rank30SerpentineK5, "rank30"),
                (WeightedRankedSupplementK5, "k5_cross"),
                (FrontTwoPartitionK5, "k5_front12"),
                (ExchangeWeightedPool14K5, "single_exchange"),
                (ExchangeUniformPool14K5, "single_exchange"),
                (ExchangeWeightedPool15K5, "single_exchange"),
                (ExchangeUniformPool15K5, "single_exchange"),
                (ConsensusAscendingSupplementK5, "k5_consensus"),
                (ConsensusRankedSupplementK5, "k5_consensus"),
                (InterleavedRank30TailK5, "rank30_interleaved_tail"),
            )
            for implementation_type, algorithm in research_implementations:
                research_implementation = cast(
                    NativeReplayStrategyImplementation, implementation_type()
                )
                fingerprint, source_hashes, runtime_dependencies = (
                    _native_implementation_fingerprint(
                        research_implementation,
                        algorithm=algorithm,
                    )
                )
                research_binding = binding_from_implementation(
                    research_implementation,
                    behavior=ReplayBehavior.DETERMINISTIC,
                    fingerprint=fingerprint,
                )
                research_id = research_binding.strategy.strategy_id
                if research_id in bindings:
                    raise ValueError(f"duplicate native BIG_LOTTO strategy id: {research_id}")
                bindings[research_id] = research_binding
                source_file = inspect.getsourcefile(type(research_implementation))
                if source_file is None:
                    raise ValueError("research strategy source is unavailable")
                source_sha256 = hashlib.sha256(Path(source_file).read_bytes()).hexdigest()
                accounts[research_id] = {
                    "status": "EXECUTABLE",
                    "strategy_version": research_binding.strategy.strategy_version,
                    "source": "EXISTING_TARGET_NATIVE_REPLAY_BINDING",
                    "source_module": type(research_implementation).__module__,
                    "source_sha256": source_sha256,
                    "implementation_fingerprint_source_sha256": source_hashes,
                    "implementation_fingerprint_runtime_dependencies": runtime_dependencies,
                    "fingerprint": fingerprint,
                    "behavior": research_binding.strategy.behavior.value,
                }
                fingerprint_sources_by_strategy[research_id] = source_hashes
                fingerprint_dependencies_by_strategy[research_id] = runtime_dependencies
    elif lottery_type is LotteryType.DAILY_539:
        for binding in t539_replay_bindings():
            bindings[binding.strategy.strategy_id] = binding
        for binding in (
            *t539_layout_bindings(),
            *t539_source_parity_bindings(),
            *t539_source_parity_layout_bindings(),
        ):
            layout_id = binding.strategy.strategy_id
            if layout_id in bindings:
                raise ValueError(f"duplicate native DAILY_539 strategy id: {layout_id}")
            bindings[layout_id] = binding
    elif lottery_type is LotteryType.POWER_LOTTO:
        for spec in (
            *WAVE1_STRATEGIES,
            *WAVE2_STRATEGIES,
            *WAVE3_STRATEGIES,
            *WAVE4_STRATEGIES,
            *WAVE5_STRATEGIES,
            *WAVE6_STRATEGIES,
            *SOURCE_FFT_STRATEGIES,
            *SOURCE_V1_STRATEGIES,
            *GSV2_POWER_STRATEGIES,
        ):
            binding = binding_from_p638_spec(spec)
            bindings[binding.strategy.strategy_id] = binding
        for binding in power_layout_bindings():
            layout_id = binding.strategy.strategy_id
            if layout_id in bindings:
                raise ValueError(f"duplicate native POWER_LOTTO strategy id: {layout_id}")
            bindings[layout_id] = binding
        for binding in powerlotto_source_fft_layout_bindings():
            layout_id = binding.strategy.strategy_id
            if layout_id in bindings:
                raise ValueError(f"duplicate native POWER_LOTTO strategy id: {layout_id}")
            bindings[layout_id] = binding
        for spec in SOURCE_V1_STRATEGIES:
            if spec.native_ticket_count < 2:
                continue
            binding = binding_from_p638_spec(power_layout_spec(spec))
            layout_id = binding.strategy.strategy_id
            if layout_id in bindings:
                raise ValueError(f"duplicate native POWER_LOTTO strategy id: {layout_id}")
            bindings[layout_id] = binding
        for spec in SPR4_SOURCE_STRATEGIES:
            for candidate in (spec, spr4_power_layout_spec(spec)):
                binding = spr4_power_binding(candidate)
                strategy_id = binding.strategy.strategy_id
                if strategy_id in bindings:
                    raise ValueError(f"duplicate native POWER_LOTTO strategy id: {strategy_id}")
                bindings[strategy_id] = binding
        for spec in GSV2_POWER_STRATEGIES:
            binding = binding_from_p638_spec(power_layout_spec(spec))
            layout_id = binding.strategy.strategy_id
            if layout_id in bindings:
                raise ValueError(f"duplicate native POWER_LOTTO strategy id: {layout_id}")
            bindings[layout_id] = binding
    for binding in fixed_best_known_layout_reference_bindings(lottery_type):
        reference_id = binding.strategy.strategy_id
        if reference_id in bindings:
            raise ValueError(f"duplicate native {lottery_type.value} strategy id: {reference_id}")
        bindings[reference_id] = binding
    for binding in fixed_layout_flr2_bindings(lottery_type):
        reference_id = binding.strategy.strategy_id
        if reference_id in bindings:
            raise ValueError(f"duplicate native {lottery_type.value} strategy id: {reference_id}")
        bindings[reference_id] = binding
    for binding in fixed_layout_flr3_bindings(lottery_type):
        reference_id = binding.strategy.strategy_id
        if reference_id in bindings:
            raise ValueError(f"duplicate native {lottery_type.value} strategy id: {reference_id}")
        bindings[reference_id] = binding
    for binding in (
        *fixed_layout_flr5_bindings(lottery_type),
        *fixed_layout_flr6_bindings(lottery_type),
    ):
        reference_id = binding.strategy.strategy_id
        if reference_id in bindings:
            raise ValueError(f"duplicate native {lottery_type.value} strategy id: {reference_id}")
        bindings[reference_id] = binding
    for binding in fixed_layout_reference_bindings(lottery_type):
        reference_id = binding.strategy.strategy_id
        if reference_id in bindings:
            raise ValueError(f"duplicate native {lottery_type.value} strategy id: {reference_id}")
        bindings[reference_id] = binding
    for descriptor in strategy_descriptors():
        if descriptor.lottery_type is not lottery_type:
            continue
        if (
            descriptor.strategy_id in SELECTION_LAYOUT_EXCLUDED_STRATEGY_IDS
            and not include_explicit_k5_research
        ):
            continue
        implementation = descriptor.implementation()
        fingerprint, source_hashes, runtime_dependencies = _native_implementation_fingerprint(
            implementation,
            algorithm=descriptor.fingerprint_algorithm,
        )
        binding = binding_from_implementation(
            implementation, behavior=descriptor.behavior, fingerprint=fingerprint
        )
        strategy_id = binding.strategy.strategy_id
        if strategy_id in bindings:
            raise ValueError(f"duplicate native strategy id: {strategy_id}")
        bindings[strategy_id] = binding
        fingerprint_sources_by_strategy[strategy_id] = source_hashes
        fingerprint_dependencies_by_strategy[strategy_id] = runtime_dependencies
    for key, binding in bindings.items():
        implementation = binding.implementation
        source_file = inspect.getsourcefile(type(implementation))
        accounts[key] = {
            "status": "EXECUTABLE",
            "strategy_version": binding.strategy.strategy_version,
            "source": "EXISTING_TARGET_NATIVE_REPLAY_BINDING",
            "source_module": type(implementation).__module__,
            "source_sha256": hashlib.sha256(Path(source_file).read_bytes()).hexdigest()
            if source_file
            else None,
            "provenance": getattr(implementation, "provenance", None),
            "model_version_or_null": getattr(implementation, "model_version", None),
            "fingerprint": binding.strategy.fingerprint,
            "implementation_fingerprint_source_sha256": fingerprint_sources_by_strategy.get(
                key, {}
            ),
            "implementation_fingerprint_runtime_dependencies": (
                fingerprint_dependencies_by_strategy.get(key, {})
            ),
            "behavior": binding.strategy.behavior.value,
        }
    for descriptor in catalog.list(lottery_type=lottery_type):
        sid = descriptor.strategy_id
        provenance = list(descriptor.provenance)
        if sid in bindings:
            if bindings[sid].strategy.strategy_version != descriptor.version:
                raise ValueError(f"native/catalog version conflict: {sid}")
            accounts[sid]["catalog_provenance"] = provenance
            continue
        if not descriptor.executable:
            accounts[sid] = {
                "status": "EXCLUDED",
                "reason": "CATALOG_NOT_EXECUTABLE",
                "catalog_provenance": provenance,
            }
            continue
        if lottery_type is LotteryType.POWER_LOTTO:
            accounts[sid] = {
                "status": "EXCLUDED",
                "reason": "NO_COMPLETE_SECOND_ZONE_REPLAY_SOURCE",
                "catalog_provenance": provenance,
            }
            continue
        try:
            cls = registry.load_adapter(sid)
            implementation = (
                instantiate_adapter(sid, cls)
                if descriptor.response_shape is ResponseShape.SINGLE_TICKET
                else instantiate_portfolio_adapter(sid, cls)
            )
            if (
                implementation.strategy_id,
                implementation.strategy_name,
                implementation.strategy_version,
            ) != (sid, descriptor.strategy_name, descriptor.version):
                raise ValueError("adapter/catalog identity mismatch")
            count = getattr(implementation, "native_ticket_count", 1)
            if count != descriptor.native_ticket_count:
                raise ValueError("adapter/catalog native ticket count mismatch")
            source_file = inspect.getsourcefile(type(implementation))
            if source_file is None:
                raise ValueError("adapter source is unavailable")
            source_sha = hashlib.sha256(Path(source_file).read_bytes()).hexdigest()
            unseeded_live_rng = (
                lottery_type is LotteryType.BIG_LOTTO
                and descriptor.response_shape is ResponseShape.SINGLE_TICKET
                and "randomness:PROCESS_GLOBAL_UNSEEDED_MATH_RANDOM_EQUIVALENT" in provenance
            )
            behavior = getattr(implementation, "replay_behavior", ReplayBehavior.DETERMINISTIC)
            seed_contract = getattr(implementation, "replay_seed_contract", None)
            wrapper_sha: str | None = None
            if unseeded_live_rng:
                wrapper_file = inspect.getsourcefile(SeededSingleTicketReplay)
                if wrapper_file is None:
                    raise ValueError("seeded replay wrapper source is unavailable")
                wrapper_sha = hashlib.sha256(Path(wrapper_file).read_bytes()).hexdigest()
                implementation = SeededSingleTicketReplay(
                    sid,
                    descriptor.strategy_name,
                    descriptor.version,
                    descriptor.min_history,
                    cast(Callable[[random.Random], Any], cls),
                )
                behavior = ReplayBehavior.SEEDED_STOCHASTIC
                seed_contract = SEED_CONTRACT
            fingerprint_payload: dict[str, object] = {
                "descriptor": asdict(descriptor),
                "source": source_sha,
            }
            dependency_sha: dict[str, str] = {}
            if (
                sid == "legacy_biglotto__evolution_engine__3df019c31ce4"
                and implementation.strategy_version
                in {
                    "v0.3",
                    "v0.4",
                    "v0.5",
                }
            ):
                dependencies: list[type[object]] = [
                    cast(type[object], _EvolutionEngine),
                    BigLottoCausalEvolutionAdapter,
                ]
                if implementation.strategy_version in {"v0.4", "v0.5"}:
                    dependencies.append(BigLottoStrictEvolutionAdapter)
                if implementation.strategy_version == "v0.5":
                    dependencies.extend([BigLottoBoundedEvolutionAdapter, CausalDrawRow])
                for dependency in dependencies:
                    dependency_file = inspect.getsourcefile(dependency)
                    if dependency_file is None:
                        raise ValueError("evolution dependency source is unavailable")
                    dependency_sha[dependency.__module__] = hashlib.sha256(
                        Path(dependency_file).read_bytes()
                    ).hexdigest()
                fingerprint_payload["dependency_sha256"] = dependency_sha
            if sid == (
                "legacy_biglotto__biglotto_diversified_ensemble_v6__8caaac8fcb5d"
                "__source_parity_v1"
            ):
                from lottolab.strategies.adapters.biglotto_wave3 import _ticket
                from lottolab.strategies.adapters.biglotto_wave10 import (
                    BigLottoDiversifiedEnsembleV6Adapter,
                )

                for dependency in (BigLottoDiversifiedEnsembleV6Adapter, _ticket, CausalDrawRow):
                    dependency_file = inspect.getsourcefile(dependency)
                    if dependency_file is None:
                        raise ValueError("V6 source-parity dependency source is unavailable")
                    dependency_sha[dependency.__module__] = hashlib.sha256(
                        Path(dependency_file).read_bytes()
                    ).hexdigest()
                fingerprint_payload["dependency_sha256"] = dependency_sha
            if seed_contract is not None:
                fingerprint_payload["seed_contract"] = seed_contract
            if unseeded_live_rng:
                fingerprint_payload.update(
                    {"seed_contract": seed_contract, "seed_wrapper_sha256": wrapper_sha}
                )
            fingerprint = identity(fingerprint_payload)
            fingerprint = _PRESERVED_ADDITIVE_PARENT_FINGERPRINTS.get(sid, fingerprint)
            strategy = ReplayStrategy(
                sid,
                descriptor.strategy_name,
                implementation.strategy_version,
                behavior,
                descriptor.native_ticket_count,
                max(descriptor.min_history, implementation.min_history),
                fingerprint=fingerprint,
                seed_contract=seed_contract,
            )
            bindings[sid] = ReplayStrategyBinding(strategy, implementation)
            accounts[sid] = {
                "status": "EXECUTABLE",
                "strategy_version": implementation.strategy_version,
                "source": descriptor.adapter_path,
                "source_sha256": source_sha,
                "dependency_sha256": dependency_sha,
                "seed_wrapper_sha256": wrapper_sha,
                "seed_contract": seed_contract,
                "behavior": behavior.value,
                "catalog_provenance": provenance,
                "model_version_or_null": None,
            }
        except Exception as exc:
            accounts[sid] = {
                "status": "BLOCKED",
                "reason": type(exc).__name__ + ": " + str(exc),
                "catalog_provenance": provenance,
            }
    if lottery_type is LotteryType.BIG_LOTTO:
        _add_selection_layouts(bindings, accounts)
    if lottery_type is LotteryType.BIG_LOTTO and include_explicit_k5_research:
        for binding in selection_ledger_bindings():
            sid = binding.strategy.strategy_id
            if sid in bindings:
                raise ValueError(f"duplicate selection ledger strategy id: {sid}")
            bindings[sid] = binding
            accounts[sid] = {
                "status": "EXECUTABLE",
                "source": "selection ledger",
                "source_sha256": cast(
                    SelectionLedgerReplay, binding.implementation
                ).spec.resource_sha256,
            }
        for spec in ledger_specs():
            if spec.strategy_id in CAUSALITY_REJECTED:
                # Keep the identity accounted for: it is known, but never bound.
                accounts[spec.strategy_id] = {
                    "status": "BLOCKED",
                    "strategy_version": spec.strategy_version,
                    "reason": CAUSALITY_REJECTED[spec.strategy_id],
                }
        for binding in native_source_bindings():
            sid = binding.strategy.strategy_id
            if sid in bindings:
                raise ValueError(f"duplicate native source strategy id: {sid}")
            bindings[sid] = binding
            accounts[sid] = {
                "status": "EXECUTABLE",
                "source": "native source producer",
                "source_sha256": cast(
                    NativeSourceReplay, binding.implementation
                ).spec.source_sha256,
            }
    # LGV1: fourteen listed parents only; runs after every parent above is bound.
    if lottery_type is LotteryType.BIG_LOTTO and include_explicit_k5_research:
        add_ledger_layout_variants(bindings, accounts)
    for strategy_id, fingerprint in _PRESERVED_ADDITIVE_PARENT_FINGERPRINTS.items():
        binding = bindings.get(strategy_id)
        if binding is not None:
            stable_strategy = replace(binding.strategy, fingerprint=fingerprint)
            bindings[strategy_id] = ReplayStrategyBinding(stable_strategy, binding.implementation)
            if strategy_id in accounts:
                accounts[strategy_id]["fingerprint"] = fingerprint
    if lottery_type is LotteryType.BIG_LOTTO:
        _add_source_order_v1_variants(bindings, accounts)
        # Only parents that already have a layout variant get one for the sibling.
        source_order_bindings = {
            f"{parent_id}__source_order_v1": bindings[f"{parent_id}__source_order_v1"]
            for parent_id in SOURCE_ORDER_V1_PARENT_IDS
            if parent_id in bindings and f"{parent_id}{STRUCTURAL_SUFFIX}" in bindings
        }
        _add_selection_layouts(source_order_bindings, accounts)
        bindings.update(source_order_bindings)
    descriptors = {item.strategy_id: item for item in catalog.list(lottery_type=lottery_type)}
    for strategy_id, binding in bindings.items():
        descriptor = descriptors.get(strategy_id)
        account = accounts[strategy_id]
        account["lifecycle_status"] = (
            descriptor.lifecycle_status.value if descriptor is not None else "UNREGISTERED"
        )
        account["data_status"] = "REBUILDABLE"
        account["source_kind"] = (
            "PRODUCTION_CATALOG" if descriptor is not None else "TARGET_NATIVE_REPLAY"
        )
        parent_id = account.get("parent_strategy_id", strategy_id)
        if parent_id == "legacy_biglotto__evolution_engine__3df019c31ce4" and bindings[
            parent_id
        ].strategy.strategy_version in {"v0.2", "v0.3", "v0.4", "v0.5"}:
            account["training_status"] = "CAUSAL_FIT_PER_TARGET"
            account["training_holdout_size"] = 50
        else:
            account["training_status"] = "NOT_TRAINABLE"
        account["source_identity"] = account.get("source_sha256") or binding.strategy.fingerprint
    return tuple(bindings[k] for k in sorted(bindings)), accounts


def _add_source_order_v1_variants(
    bindings: dict[str, ReplayStrategyBinding], accounts: JsonObject
) -> None:
    """Register source-order siblings without changing their frozen parents."""

    builder = "src/lottolab/application/biglotto_source_order_v1.py"
    builder_sha = hashlib.sha256(
        (Path(__file__).resolve().parents[3] / builder).read_bytes()
    ).hexdigest()
    pairs: list[tuple[str, str]] = []
    for parent_id in SOURCE_ORDER_V1_PARENT_IDS:
        pairs.append((parent_id, f"{parent_id}__source_order_v1"))
        parent = bindings.get(parent_id)
        layout_id = f"{parent_id}{STRUCTURAL_SUFFIX}"
        layout = bindings.get(layout_id)
        if (
            parent is not None
            and parent.strategy.native_ticket_count > MAX_LAYOUT_TICKETS
            and layout is not None
            and isinstance(layout.implementation, BigLottoLayoutAdapter)
        ):
            pairs.append((layout_id, f"{parent_id}__source_order_v1{STRUCTURAL_SUFFIX}"))
    for parent_id, strategy_id in pairs:
        parent = bindings.get(parent_id)
        if parent is None:
            continue
        if strategy_id in bindings:
            raise ValueError(f"duplicate source-order strategy id: {strategy_id}")
        implementation: ReplayStrategyImplementation
        if isinstance(parent.implementation, NativeSourceReplay):
            implementation = cast(
                ReplayStrategyImplementation,
                source_order_v1_native_replay(
                    parent.implementation,
                    strategy_id=strategy_id,
                    strategy_version=f"{parent.strategy.strategy_version}+source_order_v1",
                ),
            )
        elif isinstance(parent.implementation, (BetAdapter, PortfolioBetAdapter)):
            implementation = cast(
                ReplayStrategyImplementation,
                source_order_v1_adapter(parent.implementation, strategy_id=strategy_id),
            )
        else:
            raise ValueError(f"source-order parent has no supported runtime: {parent_id}")
        fingerprint = identity(
            {
                "contract": "BIG_LOTTO_SOURCE_ORDER_V1",
                "parent": asdict(parent.strategy),
                "source_sha256": {builder: builder_sha},
            }
        )
        binding = binding_from_implementation(
            implementation,
            behavior=parent.strategy.behavior,
            fingerprint=fingerprint,
            seed_contract=parent.strategy.seed_contract,
        )
        bindings[strategy_id] = binding
        accounts[strategy_id] = {
            "status": "EXECUTABLE",
            "strategy_version": binding.strategy.strategy_version,
            "source": builder,
            "source_sha256": builder_sha,
            "parent_strategy_id": parent_id,
            "parent_strategy_version": parent.strategy.strategy_version,
            "parent_fingerprint": parent.strategy.fingerprint,
            "fingerprint": fingerprint,
            "behavior": parent.strategy.behavior.value,
            "seed_contract": parent.strategy.seed_contract,
            "catalog_provenance": [
                f"source_order_parent:{parent_id}",
                "source_order_variant:source_order_v1",
            ],
        }


def _add_selection_layouts(
    bindings: dict[str, ReplayStrategyBinding], accounts: JsonObject
) -> None:
    """Derive the layouts only after native and catalog parents are fully bound."""
    root = Path(__file__).resolve().parents[3]
    wrapper = "src/lottolab/application/biglotto_selection_layout.py"
    sources = {
        relative: hashlib.sha256((root / relative).read_bytes()).hexdigest()
        for relative in (
            wrapper,
            "src/lottolab/application/historical_replay_adapters.py",
            "src/lottolab/research/b649_official_any_prize_exact.py",
            *_LAYOUT_SOURCES,
        )
    }
    for parent in tuple(bindings.values()):
        strategy = parent.strategy
        if isinstance(parent.implementation, FixedLayoutReferenceImplementation):
            accounts[strategy.strategy_id]["selection_layout_status"] = (
                "NOT_DERIVED_FIXED_LAYOUT_REFERENCE"
            )
            continue
        if strategy.strategy_id in SELECTION_LAYOUT_EXCLUDED_STRATEGY_IDS:
            accounts[strategy.strategy_id]["selection_layout_status"] = (
                "NOT_DERIVED_EXPLICIT_K5_RESEARCH_PORTFOLIO"
            )
            continue
        if (
            strategy.strategy_id.endswith(STRUCTURAL_SUFFIX)
            or strategy.native_ticket_count > MAX_LAYOUT_TICKETS
            or strategy.behavior is ReplayBehavior.LEGACY_NONDETERMINISTIC
        ):
            continue
        layout = BigLottoSelectionLayout(parent)
        if layout.strategy_id in bindings:
            raise ValueError(f"duplicate native BIG_LOTTO strategy id: {layout.strategy_id}")
        fingerprint = identity(
            {
                "contract": "BIG_LOTTO_OFFICIAL_ANY_PRIZE_LAYOUT_V1",
                "parent": asdict(strategy),
                "source_sha256": sources,
            }
        )
        bindings[layout.strategy_id] = binding_from_implementation(
            layout,
            behavior=strategy.behavior,
            seed_contract=strategy.seed_contract,
            fingerprint=fingerprint,
        )
        accounts[layout.strategy_id] = {
            "status": "EXECUTABLE",
            "strategy_version": layout.strategy_version,
            "source": "EXISTING_TARGET_NATIVE_REPLAY_BINDING",
            "source_module": type(layout).__module__,
            "source_sha256": sources[wrapper],
            "implementation_fingerprint_source_sha256": sources,
            "parent_strategy_id": strategy.strategy_id,
            "parent_strategy_version": strategy.strategy_version,
            "parent_fingerprint": strategy.fingerprint,
            "fingerprint": fingerprint,
            "behavior": strategy.behavior.value,
            "seed_contract": strategy.seed_contract,
            "model_version_or_null": accounts[strategy.strategy_id].get("model_version_or_null"),
        }
