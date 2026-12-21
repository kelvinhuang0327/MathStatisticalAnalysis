from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest
import tools.backend_test_durations as shard_durations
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


def test_duration_summary_aggregates_measured_phases_and_limits_files() -> None:
    events = [
        shard_durations.TimingEvent("tests/unit/test_a.py::test_one", "setup", 1.0),
        shard_durations.TimingEvent("tests/unit/test_a.py::test_one", "call", 2.0),
        shard_durations.TimingEvent("tests/unit/test_a.py::test_one", "teardown", 0.5),
        shard_durations.TimingEvent("tests/unit/test_a.py::test_two", "setup", 1.5),
        shard_durations.TimingEvent("tests/unit/test_a.py::test_two", "call", 2.5),
        shard_durations.TimingEvent("tests/unit/test_a.py::test_two", "teardown", 0.25),
        shard_durations.TimingEvent("tests/unit/test_b.py::test_one", "setup", 0.5),
        shard_durations.TimingEvent("tests/unit/test_b.py::test_one", "call", 1.0),
        shard_durations.TimingEvent("tests/unit/test_b.py::test_one", "teardown", 0.5),
    ]

    summary = shard_durations.build_summary(events, shard="shard-2", exit_code=0, limit=1)

    assert summary["complete"] is True
    assert summary["node_count"] == 3
    assert summary["file_count"] == 2
    assert summary["shard"] == "shard-2"
    assert len(summary["files"]) == 1
    top = summary["files"][0]
    assert top["test_file"] == "tests/unit/test_a.py"
    assert top["setup_seconds_observed"] == 2.5
    assert top["call_seconds_observed"] == 4.5
    assert top["teardown_seconds_observed"] == 0.75
    assert top["observed_total_seconds"] == 7.75
    assert top["missing_phase_count"] == 0
    assert summary["other_observed_total_seconds"] == 2.0
    assert summary["observed_total_seconds"] == 9.75


def test_duration_summary_marks_missing_invalid_and_unknown_reports_incomplete() -> None:
    private_path = "/private/user/test_secret.py::test_one"
    events = [
        shard_durations.TimingEvent("tests/unit/test_partial.py::test_one", "setup", 1.0),
        shard_durations.TimingEvent("tests/unit/test_partial.py::test_one", "call", float("nan")),
        shard_durations.TimingEvent(private_path, "call", 4.0),
        shard_durations.TimingEvent("tests/unit/test_partial.py::test_one", "other", 0.1),
        shard_durations.TimingEvent("tests/unit/test_partial.py::test_two", "call", -0.1),
        shard_durations.TimingEvent("tests/unit/test_partial.py::test_three", "call", float("inf")),
    ]

    summary = shard_durations.build_summary(events, shard="invalid", exit_code=5)
    encoded = shard_durations.json.dumps(summary, ensure_ascii=True)

    assert summary["complete"] is False
    assert summary["shard"] == "unknown"
    assert summary["missing_phase_count"] == 8
    assert summary["invalid_report_count"] == 4
    assert summary["unknown_file_report_count"] == 1
    assert private_path not in encoded
    assert "test_secret.py" not in encoded
    assert summary["pytest_exit_code"] == 5
    assert summary["files"][0]["setup_seconds_observed"] == 1.0
    assert summary["files"][0]["call_seconds_observed"] is None
    assert summary["files"][0]["teardown_seconds_observed"] is None


def test_duration_summary_empty_and_tied_rows_are_deterministic() -> None:
    empty = shard_durations.build_summary([], shard="shard-1", exit_code=0)
    tied_events = [
        shard_durations.TimingEvent("tests/unit/test_z.py::test_one", "call", 1.0),
        shard_durations.TimingEvent("tests/unit/test_a.py::test_one", "call", 1.0),
    ]
    tied = shard_durations.build_summary(tied_events, shard="shard-1", exit_code=0, limit=1)

    assert empty["complete"] is False
    assert empty["files"] == []
    assert empty["observed_total_seconds"] is None
    assert empty["file_count"] == 0
    assert tied["complete"] is False
    assert tied["files"][0]["test_file"] == "tests/unit/test_a.py"
    assert tied["other_observed_total_seconds"] == 1.0


def test_run_shard_preserves_environment_and_pytest_exit_code(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_run(
        command: list[str], *, cwd: Path, check: bool, env: dict[str, str]
    ) -> SimpleNamespace:
        captured["command"] = command
        captured["cwd"] = cwd
        captured["check"] = check
        captured["env"] = env
        return SimpleNamespace(returncode=7)

    monkeypatch.setenv("PYTEST_PLUGINS", "other.plugin")
    monkeypatch.setenv("BTM1_TEST_ENV", "preserved")
    monkeypatch.setattr(shard_planner.subprocess, "run", fake_run)

    exit_code = shard_planner.run_pytest_files(
        ("tests/unit/test_backend_test_shards.py",), shard_id="shard-3"
    )

    assert exit_code == 7
    assert captured["cwd"] == shard_planner.ROOT
    assert captured["check"] is False
    env = captured["env"]
    assert isinstance(env, dict)
    assert env["PYTEST_PLUGINS"] == "other.plugin,tools.backend_test_durations"
    assert env["MSA_BACKEND_TEST_SHARD"] == "shard-3"
    assert env["BTM1_TEST_ENV"] == "preserved"
