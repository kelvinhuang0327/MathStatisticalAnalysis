# pyright: reportPrivateUsage=false

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import pytest

from lottolab.application.biglotto_source_order_v1 import _close_invalid_source_output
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

    predict = _close_invalid_source_output(InvalidSourceAdapter._predict_all)

    with pytest.raises(ReplayTypedClosure, match="ORIGINAL_SOURCE_INVALID_OUTPUT"):
        predict(InvalidSourceAdapter())


def test_source_order_variant_does_not_hide_unrelated_value_error() -> None:
    class BrokenAdapter:
        def _predict_all(self) -> tuple[tuple[int, ...], ...]:
            raise ValueError("unrelated adapter bug")

    predict: Callable[..., Any] = _close_invalid_source_output(BrokenAdapter._predict_all)

    with pytest.raises(ValueError, match="unrelated adapter bug"):
        predict(BrokenAdapter())
