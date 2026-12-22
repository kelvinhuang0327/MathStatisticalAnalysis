"""Frozen parent IDs, ticket counts and minimum histories for layout replay v1."""

from lottolab.application.biglotto_ledger_layout_variants import LEDGER_LAYOUT_PARENT_IDS
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.domain.draws import LotteryType

LAYOUT_PARENTS = {
    "legacy_biglotto__auto_discovery_biglotto__06bcb164db84": (54, 50),
    "legacy_biglotto__auto_optimizer_alpha__7eaa9572e384": (25, 1),
    "legacy_biglotto__covering_strategy_research__214ecc206fc9": (40, 200),
    "legacy_biglotto__high_prize_trend_optimizer__0fc72409150e": (7, 1),
    "legacy_biglotto__backtest_biglotto_coldpool_15__2a80423e3cf5": (10, 300),
}

# Derive expected identities from the parents alone, independent of the wrappers.
SELECTION_PARENTS = {
    binding.strategy.strategy_id: binding.strategy
    for binding in native_strategy_inventory(LotteryType.BIG_LOTTO)[0]
    if not binding.strategy.strategy_id.endswith("_layout")
    and 1 <= binding.strategy.native_ticket_count <= 10
}
LEDGER_LAYOUT_PARENTS = {
    binding.strategy.strategy_id: binding.strategy
    for binding in native_strategy_inventory(
        LotteryType.BIG_LOTTO, include_explicit_k5_research=True
    )[0]
    if binding.strategy.strategy_id in LEDGER_LAYOUT_PARENT_IDS
}
LAYOUT_IDENTITIES = {
    (f"{sid}_layout", "v1") for sid, (k, _) in LAYOUT_PARENTS.items() if k > 10
} | {
    (f"{sid}_layout", f"{parent.strategy_version}+layout_v1")
    for sid, parent in SELECTION_PARENTS.items()
}
