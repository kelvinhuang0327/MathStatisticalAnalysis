"""Synthetic contract tests for the independent F4K10 completion experiment."""

from __future__ import annotations

import json
from fractions import Fraction
from typing import cast

import pytest

from lottolab.research.biglotto_fixed_ten_completion import (
    FixedTenCompletionError,
    complete_fixed_ten,
    freeze_prefix_portfolios,
    historical_probability_for_target,
    random_fixed_ten_control,
    uses_pre_rule_o,
)


def _ticket(index: int) -> tuple[int, ...]:
    start = ((index * 6) % 43) + 1
    return tuple(range(start, start + 6))


@pytest.mark.parametrize("ticket_count", [1, 5, 6, 8, 9, 10])
def test_fixed_completion_preserves_original_order_and_fills_to_ten(ticket_count: int) -> None:
    original = tuple(_ticket(index) for index in range(ticket_count))

    result = complete_fixed_ten(original, target_draw_id="synthetic-01")

    assert len(result) == 10
    assert result[:ticket_count] == original
    assert all(len(ticket) == 6 and len(set(ticket)) == 6 for ticket in result)
    assert all(1 <= number <= 49 for ticket in result for number in ticket)


@pytest.mark.parametrize("ticket_count", [0, 11])
def test_fixed_completion_rejects_zero_or_over_limit_tickets(ticket_count: int) -> None:
    original = tuple(_ticket(index) for index in range(ticket_count))

    with pytest.raises(FixedTenCompletionError):
        complete_fixed_ten(original, target_draw_id="synthetic-02")


def test_repeated_original_paid_tickets_are_retained_and_both_fillers_repeat() -> None:
    repeated = _ticket(0)
    original = (repeated, repeated, _ticket(1), _ticket(2), _ticket(3))

    fixed_first = complete_fixed_ten(original, target_draw_id="synthetic-03", seed="fixed")
    fixed_second = complete_fixed_ten(original, target_draw_id="synthetic-03", seed="fixed")
    random_first = random_fixed_ten_control(original, target_draw_id="synthetic-03", seed="fixed")
    random_second = random_fixed_ten_control(original, target_draw_id="synthetic-03", seed="fixed")

    assert fixed_first == fixed_second
    assert random_first == random_second
    assert fixed_first[: len(original)] == original
    assert fixed_first[0] == fixed_first[1] == repeated


def test_deterministic_added_tickets_limit_pair_overlap_when_feasible() -> None:
    original = tuple(tuple(range(start, start + 6)) for start in (1, 7, 13, 19, 25))

    completed = complete_fixed_ten(original, target_draw_id="synthetic-04", seed="overlap")

    for added in completed[len(original) :]:
        overlaps = [len(set(added) & set(existing)) for existing in completed if existing != added]
        assert max(overlaps) <= 3


def _source_record(winning_numbers: list[int]) -> dict[str, object]:
    payload: dict[str, object] = {
        "lottery_type": "BIG_LOTTO",
        "strategy_id": "legacy_biglotto__evolution_engine__3df019c31ce4",
        "strategy_version": "v0.5",
        "execution_status": "COMPLETE",
        "target_draw_id": "101000030",
        "cutoff_draw_id": "101000029",
        "history_count": 551,
        "source_history_provenance_status": "VERIFIED",
        "strategy_source": {
            "source_history_provenance": {
                "status": "VERIFIED",
                "hash_mismatch_count": 0,
                "unreadable_record_count": 0,
                "missing_columns": [],
            },
        },
        "expected_native_ticket_count": 5,
        "predicted_tickets": [
            {
                "ticket_position": position,
                "main_numbers": list(_ticket(position - 1)),
            }
            for position in range(1, 6)
        ],
        "winning_numbers": {"main_numbers": winning_numbers, "special_number": 9},
    }
    return {
        "cell_identity": "synthetic-cell-01",
        "lottery_type": "BIG_LOTTO",
        "strategy_id": "legacy_biglotto__evolution_engine__3df019c31ce4",
        "strategy_version": "v0.5",
        "target_draw_id": "101000030",
        "target_draw_date": "2012-04-13",
        "execution_status": "COMPLETE",
        "payload_json": json.dumps(payload),
    }


def test_freezing_is_independent_of_future_outcome_fields() -> None:
    first = _source_record([1, 2, 3, 4, 5, 6])
    second = _source_record([44, 45, 46, 47, 48, 49])
    frozen_first = freeze_prefix_portfolios(
        [first],
        sample_upper_bound="101000096",
        source_stage_visible_rows=618,
        source_stage_warmup_rows=551,
        seed="fixed-seed",
    )
    frozen_second = freeze_prefix_portfolios(
        [second],
        sample_upper_bound="101000096",
        source_stage_visible_rows=618,
        source_stage_warmup_rows=551,
        seed="fixed-seed",
    )

    assert frozen_first["frozen_ticket_digest"] == frozen_second["frozen_ticket_digest"]
    assert frozen_first["periods"] == frozen_second["periods"]


def test_freezing_rejects_history_cutoff_at_or_after_target() -> None:
    record = _source_record([1, 2, 3, 4, 5, 6])
    payload = cast(dict[str, object], json.loads(str(record["payload_json"])))
    payload["cutoff_draw_id"] = "101000030"
    record["payload_json"] = json.dumps(payload)

    with pytest.raises(FixedTenCompletionError, match="not before"):
        freeze_prefix_portfolios(
            [record],
            sample_upper_bound="101000096",
            source_stage_visible_rows=618,
            source_stage_warmup_rows=551,
        )


@pytest.mark.parametrize(
    ("target_draw_id", "expected_rule_o", "expected_probability"),
    [
        ("103000080", True, Fraction(1, 3)),
        ("103000081", False, Fraction(2, 3)),
    ],
)
def test_exact_expectation_uses_the_draw_era_at_the_exclusive_boundary(
    target_draw_id: str, expected_rule_o: bool, expected_probability: Fraction
) -> None:
    assert uses_pre_rule_o(target_draw_id) is expected_rule_o
    assert (
        historical_probability_for_target(
            target_draw_id,
            rule_o=Fraction(1, 3),
            current=Fraction(2, 3),
        )
        == expected_probability
    )
