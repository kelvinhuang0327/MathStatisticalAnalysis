from __future__ import annotations

import pytest
import tools.backend_test_shards as shard_planner
from tools.backend_test_shards import SHARD_IDS, build_assignment_plan


def test_untimed_test_file_is_assigned_with_median_weight() -> None:
    timings = {
        "tests/unit/test_known_a.py": 10.0,
        "tests/unit/test_known_b.py": 20.0,
        "tests/unit/test_known_c.py": 30.0,
        "tests/unit/test_known_d.py": 40.0,
    }
    untimed_path = "tests/unit/test_new_file.py"

    plan = build_assignment_plan(timings, [*timings, untimed_path])

    assert plan.default_seconds == 25.0
    assert plan.untimed_files == (untimed_path,)
    assert plan.assignments["shard-5"] == [untimed_path]


def test_deleted_timing_path_is_only_a_successful_integrity_reminder(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    current_path = "tests/unit/test_current_file.py"
    deleted_path = "tests/unit/test_deleted_file.py"
    monkeypatch.setattr(shard_planner, "CERTIFICATE_FILES", ())

    exit_code = shard_planner.check_integrity(
        node_ids=[f"{current_path}::test_current"],
        timing_payload={"timings_seconds": {current_path: 4.0, deleted_path: 12.0}},
    )
    output = capsys.readouterr().out

    assert exit_code == 0
    assert "SHARD_INTEGRITY=PASS" in output
    assert f"STALE_TIMING_FILES={deleted_path}" in output


def test_identical_inputs_produce_identical_file_assignments() -> None:
    timings = {
        "tests/unit/test_known_a.py": 3.0,
        "tests/unit/test_known_b.py": 7.0,
        "tests/unit/test_known_c.py": 11.0,
    }
    test_files = [
        "tests/unit/test_untimed_z.py",
        "tests/unit/test_known_c.py",
        "tests/unit/test_known_a.py",
        "tests/unit/test_untimed_a.py",
        "tests/unit/test_known_b.py",
    ]

    first = build_assignment_plan(timings, test_files)
    second = build_assignment_plan(timings, list(reversed(test_files)))

    assert first == second
    assert tuple(first.assignments) == SHARD_IDS
    assert first.untimed_files == (
        "tests/unit/test_untimed_a.py",
        "tests/unit/test_untimed_z.py",
    )
