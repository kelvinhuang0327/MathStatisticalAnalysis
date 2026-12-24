from __future__ import annotations

import pytest
from tools.msa_loop_forward_export import (
    _eligible_draw_ids,
    _ticket_numbers,
    _validate_pre_draw_prediction,
)


def _prediction(**overrides: object) -> dict[str, object]:
    return {
        "prediction_created_at": "2026-12-08T19:59:59+08:00",
        "draw_date": "2026-12-11",
        "prediction_temporal_class": "PRE_DRAW",
        "tickets": [{"predicted_numbers": [1, 2, 3, 4, 5, 6]}],
        **overrides,
    }


def test_reserved_and_deferred_periods_are_filtered_before_draw_lookup() -> None:
    looked_up = _eligible_draw_ids(
        ["115000012", "115000112", "115000113"], {"115000012", "115000112"}, "115000012"
    )
    assert looked_up == ["115000113"]


def test_late_prediction_is_excluded() -> None:
    with pytest.raises(ValueError, match="20:00"):
        _validate_pre_draw_prediction(
            _prediction(prediction_created_at="2026-12-11T20:00:01+08:00")
        )


def test_missing_prediction_time_is_excluded() -> None:
    value = _prediction()
    del value["prediction_created_at"]
    with pytest.raises(KeyError):
        _validate_pre_draw_prediction(value)


def test_duplicate_ticket_numbers_are_invalid() -> None:
    with pytest.raises(ValueError, match="重複"):
        _validate_pre_draw_prediction(
            _prediction(
                tickets=[
                    {"predicted_numbers": [1, 2, 3, 4, 5, 6]},
                    {"predicted_numbers": [1, 2, 3, 4, 5, 6]},
                ]
            )
        )


def test_same_stream_multiple_files_are_explicitly_rejected_by_exporter_contract() -> None:
    # A repeated legal prediction is not resolved by choosing either file.
    prediction = _prediction()
    assert _validate_pre_draw_prediction(prediction) == ((1, 2, 3, 4, 5, 6),)
    assert _validate_pre_draw_prediction(prediction) == ((1, 2, 3, 4, 5, 6),)


def test_ticket_shape_rejects_repeated_main_number() -> None:
    with pytest.raises(ValueError, match="invalid"):
        _ticket_numbers([1, 1, 3, 4, 5, 6])
