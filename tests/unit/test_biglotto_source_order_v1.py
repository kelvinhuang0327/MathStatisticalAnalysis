from __future__ import annotations

import pytest

from lottolab.application.biglotto_source_order_v1 import source_order_v1_adapter_type
from lottolab.application.use_cases.historical_replay_controller import ReplayTypedClosure
from lottolab.strategies.adapters.base import InvalidOutput


@pytest.mark.parametrize(
    "error",
    (
        ValueError("FROZEN_UNIFIED_INVALID_TICKET"),
        InvalidOutput(
            "legacy_biglotto__backtest_radical_strategy__e54cc0812bc6: "
            "frozen donor emitted fewer than six legal candidates"
        ),
    ),
)
def test_source_order_variant_marks_original_invalid_output_as_closure(
    error: Exception,
) -> None:
    class InvalidSourceAdapter:
        def _predict_all(self) -> tuple[tuple[int, ...], ...]:
            raise error

    variant = source_order_v1_adapter_type(
        InvalidSourceAdapter,
        strategy_id="legacy_biglotto__fixture__source_order_v1",
        strategy_name="fixture source order",
        strategy_version="v0.1+source_order_v1",
        parent_variant_types={},
    )

    with pytest.raises(ReplayTypedClosure, match="ORIGINAL_SOURCE_INVALID_OUTPUT"):
        variant()._predict_all()  # type: ignore[attr-defined]


def test_source_order_variant_does_not_hide_unrelated_value_error() -> None:
    class BrokenAdapter:
        def _predict_all(self) -> tuple[tuple[int, ...], ...]:
            raise ValueError("unrelated adapter bug")

    variant = source_order_v1_adapter_type(
        BrokenAdapter,
        strategy_id="legacy_biglotto__fixture__source_order_v1",
        strategy_name="fixture source order",
        strategy_version="v0.1+source_order_v1",
        parent_variant_types={},
    )

    with pytest.raises(ValueError, match="unrelated adapter bug"):
        variant()._predict_all()  # type: ignore[attr-defined]
