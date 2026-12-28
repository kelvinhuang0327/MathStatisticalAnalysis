from __future__ import annotations

import json
from collections import Counter
from dataclasses import replace
from pathlib import Path

import pytest
from tools.msa_ticket_family_audit import (
    Identity,
    SummaryRow,
    Ticket,
    TicketEvidence,
    compare_cell,
    holm_adjust,
    read_experiment,
    read_target_audit,
    ticket_key,
)


def row(
    name: str,
    *,
    strategy: str,
    success: int = 1,
    raw_p: float | None = 0.03,
    product_rank: int | None = 1,
    product_size: int | None = 1,
    product_holm: float | None = 0.03,
    product_group_id: str | None = "family",
    ticket_count: int = 1,
) -> SummaryRow:
    return SummaryRow(
        identity=Identity(name, strategy, "v1", "exec-v1", "dataset-v1"),
        source_row_number=1,
        lottery="POWER_LOTTO",
        window="FULL",
        ranked=True,
        ticket_count=ticket_count,
        target_ids=(100,),
        all_target_ids=(100,),
        warmup_excluded_count=0,
        successes=success,
        evaluated=1,
        structural_gain=0.1,
        raw_p=raw_p,
        product_rank=product_rank,
        product_group_size=product_size,
        product_holm=product_holm,
        product_group_id=product_group_id,
    )


def evidence(
    owner: Identity,
    *,
    tickets: tuple[Ticket, ...] | None = None,
    draw_main: tuple[int, ...] = (7, 8, 9, 10, 11, 12),
    draw_special: tuple[int, ...] = (2,),
) -> TicketEvidence:
    return TicketEvidence(
        identity=owner,
        lottery="POWER_LOTTO",
        target_id=100,
        draw_date="2026-01-01",
        draw_main=draw_main,
        draw_special=draw_special,
        tickets=tickets or (Ticket((1, 2, 3, 4, 5, 6), (1,)),),
    )


def test_holm_ties_and_missing_p_take_a_slot_but_return_empty() -> None:
    assert holm_adjust((0.01, 0.01, 0.08, None)) == (0.04, 0.04, 0.16, None)
    assert holm_adjust(()) == ()


def test_group_holm_uses_one_ticket_multiset_and_reports_row_once_scenario() -> None:
    first = row(
        "run-a",
        strategy="alpha",
        success=1,
        raw_p=0.03,
        product_rank=1,
        product_size=2,
        product_holm=0.06,
    )
    alias = row(
        "run-b",
        strategy="beta",
        success=1,
        raw_p=0.03,
        product_rank=1,
        product_size=2,
        product_holm=0.06,
    )
    other = row(
        "run-c",
        strategy="gamma",
        success=0,
        raw_p=0.20,
        product_rank=2,
        product_size=2,
        product_holm=0.20,
    )
    ticket = Ticket((1, 2, 3, 4, 5, 6), (1,))
    other_ticket = Ticket((1, 2, 3, 4, 5, 6), (3,))
    totals, differences = compare_cell(
        [first, alias, other],
        [
            evidence(first.identity, tickets=(ticket,)),
            evidence(alias.identity, tickets=(ticket,)),
            evidence(other.identity, tickets=(other_ticket,)),
        ],
    )

    assert totals["families"] == 1
    assert totals["ticket_groups"] == 2
    assert totals["rank_errors"] == 0
    assert totals["group_size_errors"] == 0
    assert totals["product_holm_changed_rows"] == 0
    assert totals["row_once_changed_p_rows"] == 2
    assert totals["row_once_max_abs_diff"] == pytest.approx(0.03)
    assert [item.expected_rank for item in differences] == [1, 1, 2]
    assert [item.family_holm for item in differences] == [0.06, 0.06, 0.20]
    assert [item.row_holm for item in differences] == [0.09, 0.09, 0.20]


def test_ticket_key_keeps_second_area_and_duplicate_paid_tickets() -> None:
    owner = Identity("run", "strategy", "v1", "exec", "data")
    ticket = Ticket((1, 2, 3, 4, 5, 6), (1,))
    second_area_variant = Ticket((1, 2, 3, 4, 5, 6), (2,))
    once = evidence(owner, tickets=(ticket,))
    twice = evidence(owner, tickets=(ticket, ticket))
    changed_second_area = evidence(owner, tickets=(second_area_variant,))

    assert ticket_key(once) != ticket_key(twice)
    assert ticket_key(once) != ticket_key(changed_second_area)


def test_single_row_single_group_and_multiple_rows_single_group_are_distinct_cases() -> None:
    one = row(
        "run-a",
        strategy="alpha",
        product_rank=None,
        product_size=1,
        product_holm=None,
        product_group_id=None,
    )
    one_totals, _ = compare_cell([one], [evidence(one.identity)])
    assert one_totals["single_row_single_ticket_group"] == 1
    assert one_totals["rank_errors"] == 0

    left = row(
        "run-b",
        strategy="alpha",
        product_rank=1,
        product_size=1,
        product_holm=0.03,
        product_group_id="same-ticket-group",
    )
    right = row(
        "run-c",
        strategy="beta",
        product_rank=1,
        product_size=1,
        product_holm=0.03,
        product_group_id="same-ticket-group",
    )
    totals, differences = compare_cell(
        [left, right], [evidence(left.identity), evidence(right.identity)]
    )
    assert totals["multi_row_single_ticket_group"] == 1
    assert [item.expected_rank for item in differences] == [1, 1]
    assert [item.family_holm for item in differences] == [0.03, 0.03]


def test_different_draw_evidence_splits_families() -> None:
    left = row(
        "run-a",
        strategy="alpha",
        product_rank=None,
        product_size=1,
        product_holm=None,
        product_group_id=None,
    )
    right = row(
        "run-b",
        strategy="beta",
        product_rank=None,
        product_size=1,
        product_holm=None,
        product_group_id=None,
    )
    totals, _ = compare_cell(
        [left, right],
        [
            evidence(left.identity),
            evidence(right.identity, draw_main=(13, 14, 15, 16, 17, 18)),
        ],
    )
    assert totals["families"] == 2
    assert totals["ticket_groups"] == 2


def test_rank_and_holm_mutations_are_detected_even_if_product_rank_is_missing() -> None:
    first = row(
        "run-a",
        strategy="alpha",
        product_rank=None,
        product_size=2,
        product_holm=0.50,
        product_group_id="family",
    )
    second = row(
        "run-b",
        strategy="beta",
        success=0,
        raw_p=0.20,
        product_rank=2,
        product_size=2,
        product_holm=0.20,
        product_group_id="family",
    )
    second_ticket = Ticket((1, 2, 3, 4, 5, 6), (3,))
    totals, differences = compare_cell(
        [first, second],
        [evidence(first.identity), evidence(second.identity, tickets=(second_ticket,))],
    )
    assert totals["comparable_rows"] == 2
    assert totals["rank_errors"] == 1
    assert totals["product_holm_changed_rows"] == 1
    assert differences[0].expected_rank == 1


def test_missing_period_evidence_is_a_hard_failure() -> None:
    item = row("run-a", strategy="alpha")
    with pytest.raises(ValueError, match="evidence target mismatch"):
        compare_cell([item], [])


def test_duplicate_full_identity_is_preserved_and_counted() -> None:
    original = row("run-a", strategy="alpha", product_rank=1, product_size=1)
    duplicate = replace(original, source_row_number=2, raw_p=0.04)
    totals, differences = compare_cell([original, duplicate], [evidence(original.identity)])

    assert totals["duplicate_identity_rows"] == 1
    assert totals["duplicate_identity_conflicts"] == 1
    assert totals["assigned_rows"] == 2
    assert [item.source_row_number for item in differences] == [1, 2]


def test_experiment_reader_rejects_out_of_bound_and_missing_target_ids(tmp_path: Path) -> None:
    identity = {
        "run_id": "r",
        "strategy_id": "s",
        "strategy_version": "v1",
        "execution_version": "e1",
        "dataset_identity": "d1",
    }
    item = {
        **identity,
        "lottery_type": "POWER_LOTTO",
        "window": "FULL",
        "rank": 1,
        "ticket_count": 1,
        "target_ids": ["114000066"],
        "successes": 1,
        "evaluated": 1,
        "comparison_rank": 1,
        "comparison_group_size": 1,
        "predictive_gain_p_value": 0.2,
        "comparison_p_holm": 0.2,
    }
    path = tmp_path / "POWER_LOTTO_FULL_experiment.json"
    path.write_text(json.dumps([item]), encoding="utf-8")
    with pytest.raises(ValueError, match="selection upper bound"):
        read_experiment(path, lottery="POWER_LOTTO", window="FULL", end=114000065)

    item["target_ids"] = []
    path.write_text(json.dumps([item]), encoding="utf-8")
    with pytest.raises(ValueError, match="target_ids"):
        read_experiment(path, lottery="POWER_LOTTO", window="FULL", end=114000065)


def test_experiment_reader_excludes_warmup_ids_from_the_family_scope(tmp_path: Path) -> None:
    item = {
        "run_id": "r",
        "strategy_id": "s",
        "strategy_version": "v1",
        "execution_version": "e1",
        "dataset_identity": "d1",
        "lottery_type": "POWER_LOTTO",
        "window": "FULL",
        "rank": 1,
        "ticket_count": 1,
        "target_ids": ["114000063", "114000064", "114000065"],
        "warmup_excluded_count": 1,
        "successes": 1,
        "evaluated": 2,
        "comparison_rank": 1,
        "comparison_group_size": 1,
        "predictive_gain_p_value": 0.2,
        "comparison_p_holm": 0.2,
    }
    path = tmp_path / "POWER_LOTTO_FULL_experiment.json"
    path.write_text(json.dumps([item]), encoding="utf-8")
    parsed = read_experiment(path, lottery="POWER_LOTTO", window="FULL", end=114000065)

    assert parsed[0].all_target_ids == (114000063, 114000064, 114000065)
    assert parsed[0].target_ids == (114000064, 114000065)
    assert parsed[0].warmup_excluded_count == 1


def test_bounded_target_audit_reader_keeps_multiplicity_and_rejects_future_ids(
    tmp_path: Path,
) -> None:
    path = tmp_path / "POWER_LOTTO_FULL_bounded-target-audit.jsonl"
    path.write_text(
        '{"lottery_type":"POWER_LOTTO","target_draw_id":"114000064"}\n'
        '{"lottery_type":"POWER_LOTTO","target_draw_id":"114000064"}\n',
        encoding="utf-8",
    )
    assert read_target_audit(path, lottery="POWER_LOTTO", end=114000065) == Counter({114000064: 2})

    path.write_text(
        '{"lottery_type":"POWER_LOTTO","target_draw_id":"114000066"}\n',
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="upper bound"):
        read_target_audit(path, lottery="POWER_LOTTO", end=114000065)
