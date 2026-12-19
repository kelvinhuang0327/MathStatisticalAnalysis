from __future__ import annotations

import json
import unittest
from collections.abc import Sequence
from typing import Any

from tools.msa_ranking_partition_audit import (
    analyze_snapshot,
    audit_rows,
    target_evidence,
)


def make_row(**overrides: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "strategy_id": "strategy-a",
        "strategy_version": "v1",
        "registered": True,
        "rank": 1,
        "rate": 0.5,
        "evaluated": 2,
        "successes": 1,
        "ranking_exclusion_reason": None,
        "execution_version": "exec-a",
        "dataset_identity": "dataset-a",
        "run_id": "run-a",
        "scope_status": "MANIFEST",
        "ticket_count": 2,
        "target_ids": ["target-a", "target-b"],
        "warmup_excluded_count": 0,
    }
    row.update(overrides)
    return row


def report(rows: Sequence[Any]) -> dict[str, Any]:
    return audit_rows(
        rows,
        lottery="BIG_LOTTO",
        window="FULL",
        snapshot_sha256="a" * 64,
    )


class RankingPartitionAuditTests(unittest.TestCase):
    def test_same_complete_identity_with_different_result_is_conflict(self) -> None:
        first = make_row()
        second = make_row(successes=2, rate=1.0)
        counts = report([first, second])["counts"]
        self.assertEqual(counts["original_conflicting_group_count"], 1)
        self.assertEqual(counts["same_complete_identity_result_conflict_group_count"], 1)
        self.assertEqual(counts["baseline_row_count_accounted"], 2)

    def test_explicit_null_and_positive_ticket_counts_remain_partitions(self) -> None:
        result = report([make_row(ticket_count=None), make_row(ticket_count=2)])
        counts = result["counts"]
        self.assertEqual(counts["original_conflicting_group_count"], 0)
        self.assertEqual(counts["ticket_count_partition_group_count"], 1)
        self.assertEqual(counts["explicit_null_vs_positive_group_count"], 1)
        self.assertEqual(counts["explicit_null_ticket_count_row_count"], 1)
        self.assertEqual(counts["same_complete_identity_result_conflict_group_count"], 0)
        partitions = result["group_samples"][0]["ticket_partitions"]
        self.assertEqual(
            {(item["state"], item["ticket_count"]) for item in partitions},
            {("EXPLICIT_NULL", None), ("POSITIVE", 2)},
        )

    def test_null_zero_and_missing_ticket_count_are_distinct(self) -> None:
        rows = [
            make_row(ticket_count=None),
            make_row(ticket_count=0),
            {key: value for key, value in make_row().items() if key != "ticket_count"},
        ]
        counts = report(rows)["counts"]
        self.assertEqual(counts["ticket_count_partition_group_count"], 1)
        self.assertEqual(counts["explicit_null_ticket_count_row_count"], 1)
        self.assertEqual(counts["missing_ticket_count_row_count"], 1)
        self.assertEqual(counts["invalid_ticket_count_row_count"], 1)
        self.assertEqual(counts["same_complete_identity_result_conflict_group_count"], 0)

    def test_scope_run_and_target_sets_are_not_combined(self) -> None:
        rows = [
            make_row(),
            make_row(scope_status="OUTSIDE_MANIFEST"),
            make_row(run_id="run-b"),
            make_row(target_ids=["target-a", "target-c"]),
        ]
        counts = report(rows)["counts"]
        self.assertEqual(counts["coarse_group_count"], 2)
        self.assertEqual(counts["scope_partition_group_count"], 1)
        self.assertEqual(counts["target_or_warmup_partition_group_count"], 1)
        self.assertEqual(counts["baseline_row_count_accounted"], 4)

    def test_exact_duplicates_are_reported_separately(self) -> None:
        counts = report([make_row(), make_row()])["counts"]
        self.assertEqual(counts["exact_duplicate_row_count"], 1)
        self.assertEqual(counts["same_complete_identity_result_conflict_group_count"], 0)

    def test_target_order_and_warmup_boundary_are_part_of_partition_evidence(self) -> None:
        first = target_evidence(make_row(target_ids=["a", "b", "c"], warmup_excluded_count=1))
        reordered = target_evidence(make_row(target_ids=["b", "a", "c"], warmup_excluded_count=1))
        self.assertEqual(first["target_set_sha256"], reordered["target_set_sha256"])
        self.assertNotEqual(first["ordered_target_sha256"], reordered["ordered_target_sha256"])
        self.assertNotEqual(first["evaluated_target_sha256"], reordered["evaluated_target_sha256"])
        self.assertEqual(first["warmup_excluded_count"], 1)

    def test_duplicate_target_ids_and_invalid_warmup_are_visible_without_raw_ids(self) -> None:
        duplicate = target_evidence(make_row(target_ids=["private-id", "private-id"]))
        invalid = target_evidence(make_row(warmup_excluded_count=3))
        self.assertEqual(duplicate["duplicate_target_ids"], 1)
        self.assertEqual(invalid["target_evidence_issue"], "INVALID_WARMUP_BOUNDARY")
        encoded = json.dumps(report([make_row(target_ids=["private-id", "private-id"])]))
        self.assertNotIn("private-id", encoded)

    def test_empty_input_and_explicit_selected_snapshot_scope(self) -> None:
        empty = report([])
        self.assertEqual(empty["counts"]["raw_row_count"], 0)
        selected = analyze_snapshot(
            {"rankings": {"BIG_LOTTO/FULL": [make_row()]}},
            lottery="BIG_LOTTO",
            window="FULL",
            snapshot_sha256="b" * 64,
        )
        self.assertEqual(selected["counts"]["raw_row_count"], 1)
        with self.assertRaises(ValueError):
            analyze_snapshot(
                {"rankings": {"BIG_LOTTO/RECENT_50": [make_row()]}},
                lottery="BIG_LOTTO",
                window="FULL",
                snapshot_sha256="b" * 64,
            )


if __name__ == "__main__":
    unittest.main()
