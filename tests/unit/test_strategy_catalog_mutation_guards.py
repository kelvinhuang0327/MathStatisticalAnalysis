# pyright: reportPrivateUsage=false

from dataclasses import replace

import pytest
from tests.unit import test_biglotto_concentrated_pool_adapter as pool_tests
from tests.unit import test_strategy_catalog as catalog_tests

from lottolab.strategies import catalog as catalog_module
from lottolab.strategies.catalog import DuplicateStrategyIdError


def test_missing_registration_is_caught_by_strategy_content_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    strategy_id = pool_tests.STRATEGY_ID
    descriptors = tuple(
        item for item in catalog_module._PRODUCTION_DESCRIPTORS if item.strategy_id != strategy_id
    )
    monkeypatch.setattr(catalog_module, "_PRODUCTION_DESCRIPTORS", descriptors)

    with pytest.raises(AssertionError, match="must be registered exactly once; found 0"):
        pool_tests.test_catalog_registry_and_production_portfolio_path_match_donor()


def test_duplicate_registration_is_caught_by_production_catalog_construction(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    descriptors = catalog_module._PRODUCTION_DESCRIPTORS
    monkeypatch.setattr(
        catalog_module, "_PRODUCTION_DESCRIPTORS", (*descriptors, descriptors[0])
    )

    with pytest.raises(DuplicateStrategyIdError):
        catalog_tests.test_production_catalog_invariants()


def test_version_change_is_caught_by_strategy_content_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    strategy_id = pool_tests.STRATEGY_ID
    descriptors = tuple(
        replace(item, version="v999-k2-probe") if item.strategy_id == strategy_id else item
        for item in catalog_module._PRODUCTION_DESCRIPTORS
    )
    monkeypatch.setattr(catalog_module, "_PRODUCTION_DESCRIPTORS", descriptors)

    with pytest.raises(AssertionError):
        pool_tests.test_catalog_registry_and_production_portfolio_path_match_donor()


def test_order_swap_is_caught_by_central_approved_order_check(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    first_id = "legacy_biglotto__covering_strategy_research__214ecc206fc9__source_order_v1"
    second_id = "legacy_biglotto__backtest_sum_constraint__acb3b118300d__source_order_v1"
    descriptors = list(catalog_module._PRODUCTION_DESCRIPTORS)
    first_index = next(
        index for index, item in enumerate(descriptors) if item.strategy_id == first_id
    )
    second_index = next(
        index for index, item in enumerate(descriptors) if item.strategy_id == second_id
    )
    descriptors[first_index], descriptors[second_index] = (
        descriptors[second_index],
        descriptors[first_index],
    )
    monkeypatch.setattr(catalog_module, "_PRODUCTION_DESCRIPTORS", tuple(descriptors))

    with pytest.raises(AssertionError):
        catalog_tests.test_catalog_preserves_approved_strategy_append_order()
