"""Frozen parent IDs, ticket counts and minimum histories for layout replay v1."""

LAYOUT_PARENTS = {
    "legacy_biglotto__auto_discovery_biglotto__06bcb164db84": (54, 50),
    "legacy_biglotto__auto_optimizer_alpha__7eaa9572e384": (25, 1),
    "legacy_biglotto__covering_strategy_research__214ecc206fc9": (40, 200),
    "legacy_biglotto__high_prize_trend_optimizer__0fc72409150e": (7, 1),
    "legacy_biglotto__backtest_biglotto_coldpool_15__2a80423e3cf5": (10, 300),
}
LAYOUT_IDENTITIES = {(f"{sid}_layout", "v1") for sid in LAYOUT_PARENTS}
