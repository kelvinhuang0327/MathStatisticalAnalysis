# pyright: reportPrivateUsage=false

from __future__ import annotations

from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.domain.draws import LotteryType
from lottolab.strategies.adapters.biglotto_batch16 import (
    _covering_source_order_anchor_k,
    _covering_source_order_random_baseline,
    _covering_source_order_zero_overlap,
)
from lottolab.strategies.adapters.biglotto_batch17 import _sumc_legacy_numpy_argsort
from lottolab.strategies.catalog import production_catalog


def test_covering_seeded_groups_match_numpy_randomstate_42() -> None:
    assert _covering_source_order_zero_overlap(5, seed=42) == [
        [14, 18, 28, 45, 46, 48],
        [5, 13, 20, 26, 27, 32],
        [4, 7, 9, 35, 41, 42],
        [10, 16, 17, 25, 34, 47],
        [1, 6, 30, 31, 33, 44],
    ]
    assert _covering_source_order_anchor_k(5, 2, seed=42) == [
        [14, 18, 28, 45, 46, 48],
        [14, 20, 26, 27, 32, 46],
        [5, 9, 13, 14, 35, 46],
        [4, 7, 14, 41, 42, 46],
        [10, 14, 16, 17, 46, 47],
    ]
    assert _covering_source_order_anchor_k(5, 3, seed=42) == [
        [14, 18, 28, 45, 46, 48],
        [14, 26, 27, 32, 46, 48],
        [5, 13, 14, 20, 46, 48],
        [4, 9, 14, 35, 46, 48],
        [7, 14, 41, 42, 46, 48],
    ]
    assert _covering_source_order_anchor_k(5, 4, seed=42) == [
        [14, 18, 28, 45, 46, 48],
        [14, 26, 27, 45, 46, 48],
        [14, 20, 32, 45, 46, 48],
        [5, 13, 14, 45, 46, 48],
        [9, 14, 35, 45, 46, 48],
    ]
    assert _covering_source_order_random_baseline(5, seed=42) == [
        [14, 18, 28, 45, 46, 48],
        [3, 30, 39, 40, 45, 46],
        [2, 4, 6, 18, 40, 49],
        [4, 12, 18, 37, 46, 48],
        [7, 8, 13, 16, 34, 38],
    ]


def test_sum_constraint_numpy_argsort_preserves_donor_tie_order() -> None:
    scores = [float(index) for index in range(49)]
    scores[0] = scores[44] = 100.5
    ranked = _sumc_legacy_numpy_argsort(scores)[::-1]
    assert ranked[:2] == [0, 44]


def test_source_order_versions_are_additive_catalog_entries() -> None:
    catalog = production_catalog()
    covering_old = catalog.get("legacy_biglotto__covering_strategy_research__214ecc206fc9")
    covering_new = catalog.get(
        "legacy_biglotto__covering_strategy_research__214ecc206fc9__source_order_v1"
    )
    sum_old = catalog.get("legacy_biglotto__backtest_sum_constraint__acb3b118300d")
    sum_new = catalog.get(
        "legacy_biglotto__backtest_sum_constraint__acb3b118300d__source_order_v1"
    )

    assert covering_old.version == "v0.1"
    assert covering_new.version == "v1.0"
    assert covering_old.native_ticket_count == covering_new.native_ticket_count == 40
    assert sum_old.version == "v0.1"
    assert sum_new.version == "v1.0"
    assert sum_old.native_ticket_count == sum_new.native_ticket_count == 3



def test_source_order_successors_preserve_parent_identity_fingerprints() -> None:
    bindings, _ = native_strategy_inventory(LotteryType.BIG_LOTTO)
    by_id = {binding.strategy.strategy_id: binding.strategy for binding in bindings}

    assert (
        by_id["legacy_biglotto__covering_strategy_research__214ecc206fc9"].fingerprint
        == "01462efe88f6c8f874466ef307f968016b6717610f66ad21ffd82fc66ab3b5fd"
    )
    assert (
        by_id["legacy_biglotto__backtest_sum_constraint__acb3b118300d"].fingerprint
        == "ed9464715f8b435fae18643985f6cd9862a70fa07f1ccf092201a17dfaee3ee5"
    )
