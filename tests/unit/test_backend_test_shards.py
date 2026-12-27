from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
import tools.backend_test_durations as shard_durations
import tools.backend_test_shards as shard_planner
from tools.backend_shard_config import SHARD_COUNT, SHARD_IDS
from tools.backend_test_shards import build_assignment_plan

import lottolab.research.bounded_coverage_optimizer as slow_optimizer


def _write_ci_run_records(
    destination: Path,
    run_id: int,
    durations: dict[str, tuple[str, float]],
) -> None:
    lines: list[str] = []
    for shard in SHARD_IDS:
        files = [
            {"test_file": path, "observed_total_seconds": seconds, "complete": True}
            for path, (owner_shard, seconds) in durations.items()
            if owner_shard == shard
        ]
        lines.append(
            json.dumps(
                {
                    "run_id": run_id,
                    "job_id": run_id * 10 + int(shard.removeprefix("shard-")),
                    "shard": shard,
                    "record": {
                        "schema_version": 1,
                        "shard": shard,
                        "pytest_exit_code": 0,
                        "complete": True,
                        "files": files,
                    },
                }
            )
        )
    destination.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _write_ci_shard_totals(destination: Path, run_id: int, slowest_seconds: float) -> None:
    lines: list[str] = []
    for shard in SHARD_IDS:
        seconds = slowest_seconds if shard == "shard-1" else 1.0
        lines.append(
            json.dumps(
                {
                    "run_id": run_id,
                    "run_attempt": 1,
                    "shard": shard,
                    "record": {
                        "schema_version": 1,
                        "shard": shard,
                        "pytest_exit_code": 0,
                        "complete": True,
                        "observed_total_seconds": seconds,
                    },
                }
            )
        )
    destination.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_untimed_test_file_is_assigned_with_median_weight(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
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

    first = "tests/unit/test_first.py"
    second = "tests/unit/test_second.py"
    missing = "tests/unit/test_missing.py"
    node_ids = [f"{path}::test_case" for path in (first, second, missing)]
    timings_path = tmp_path / "backend_test_timings.json"
    timings_path.write_text(
        json.dumps({"timings_seconds": {"tests/unit/test_stale.py": 99.0}}),
        encoding="utf-8",
    )
    run_paths = [tmp_path / f"run-{run_id}.jsonl" for run_id in (701, 702, 703)]
    first_seconds = (10.0, 12.0, 14.0)
    second_seconds = (4.0, 6.0, 8.0)
    for index, run_path in enumerate(run_paths):
        _write_ci_run_records(
            run_path,
            701 + index,
            {
                first: ("shard-1", first_seconds[index]),
                second: ("shard-2", second_seconds[index]),
            },
        )

    monkeypatch.setattr(shard_planner, "CERTIFICATE_FILES", ())
    monkeypatch.setattr(shard_planner, "ROOT", tmp_path)
    monkeypatch.setattr(shard_planner, "TIMINGS_PATH", timings_path)
    monkeypatch.setattr(shard_planner, "_collect_node_ids", lambda: node_ids)
    monkeypatch.setattr(
        sys,
        "argv",
        ["backend_test_shards.py", "--refresh-timings", *(str(path) for path in run_paths)],
    )

    assert shard_planner.main() == 0

    output = capsys.readouterr().out
    payload = json.loads(timings_path.read_text(encoding="utf-8"))
    assert "TIMING_CI_RUNS=701:1,702:1,703:1" in output
    assert f"TIMING_CI_SHARD_RECORDS={3 * SHARD_COUNT}" in output
    assert "NO_RECORD_DURATION_FILES=1" in output
    assert payload["timings_seconds"] == {first: 12.0, missing: 9.0, second: 6.0}
    assert payload["defaulted_seconds"] == {missing: 9.0}
    assert f"NO_RECORD_DURATION_PATHS={missing}" in output
    assert payload["source_run_ids"] == [701, 702, 703]
    assert payload["source_run_attempts"] == [1, 1, 1]
    assert payload["timing_overrides_seconds"] == {}

    plan = build_assignment_plan(
        payload["timings_seconds"],
        {first, second, missing},
        set(payload["defaulted_seconds"]),
    )
    assert plan.untimed_files == (missing,)
    assigned_duration = sum(
        payload["timings_seconds"][path]
        for paths in plan.assignments.values()
        for path in paths
    )
    assert assigned_duration == 27.0

    incomplete_path = tmp_path / "run-801.jsonl"
    _write_ci_run_records(
        incomplete_path,
        801,
        {"tests/unit/test_a.py": ("shard-1", 2.0)},
    )
    rows = incomplete_path.read_text(encoding="utf-8").splitlines()
    rows[0] = rows[0].replace('"complete": true', '"complete": false', 1)
    incomplete_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    with pytest.raises(ValueError, match="incomplete or unsuccessful"):
        shard_planner.read_ci_duration_records([incomplete_path])


@pytest.mark.parametrize(
    ("slowest_runs", "recommendation"),
    [
        ((12.9, 12.9, 12.9), "NO_CHANGE"),
        ((12.9, 14.0, 12.9), "NO_CHANGE"),
        ((14.0, 14.0, 14.0), "REBUILD_TIMINGS"),
    ],
    ids=("no-deviation", "one-deviation", "three-consecutive-deviations"),
)
def test_drift_reports_only_three_latest_deviations_and_is_read_only(
    slowest_runs: tuple[float, float, float],
    recommendation: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    timing_path = tmp_path / "backend_test_timings.json"
    timing_path.write_text(
        json.dumps({"timings_seconds": {"tests/unit/test_known.py": 10.0}}),
        encoding="utf-8",
    )
    original_timing = timing_path.read_bytes()
    run_paths = [tmp_path / f"run-{run_id}.jsonl" for run_id in (801, 802, 803)]
    for run_path, run_id, slowest_seconds in zip(
        run_paths, (801, 802, 803), slowest_runs, strict=True
    ):
        _write_ci_shard_totals(run_path, run_id, slowest_seconds)

    monkeypatch.setattr(shard_planner, "TIMINGS_PATH", timing_path)
    monkeypatch.setattr(
        shard_planner,
        "_collect_node_ids",
        lambda: pytest.fail("drift must not collect or write test data"),
    )
    monkeypatch.setattr(
        sys,
        "argv",
        ["backend_test_shards.py", "--drift", *(str(path) for path in run_paths)],
    )

    assert shard_planner.main() == 0

    output = capsys.readouterr().out
    assert f"DRIFT_RECOMMENDATION={recommendation}" in output
    assert timing_path.read_bytes() == original_timing
    assert output.count("DRIFT_RUN=") == len(run_paths)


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
    assert "SHARD_ESTIMATE_SECONDS=" in output
    assert "SLOWEST_FASTEST_RATIO=INF NO_RECORD_FILES=0" in output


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
    assert len(first.assignments) == SHARD_COUNT
    assert first.untimed_files == (
        "tests/unit/test_untimed_a.py",
        "tests/unit/test_untimed_z.py",
    )

    defaulted = {f"tests/unit/test_missing_{index:02d}.py" for index in range(10)}
    balanced = build_assignment_plan({path: 0.0 for path in defaulted}, defaulted, defaulted)
    expected_sizes = sorted(
        len(defaulted) // SHARD_COUNT + (index < len(defaulted) % SHARD_COUNT)
        for index in range(SHARD_COUNT)
    )
    assert sorted(len(paths) for paths in balanced.assignments.values()) == expected_sizes

    calls = 0
    original = slow_optimizer.exact_portfolio_coverage

    def counted_exact_coverage(
        pool_size: int,
        draw_size: int,
        minimum_matches: int,
        portfolio: tuple[tuple[int, ...], ...],
    ) -> object:
        nonlocal calls
        calls += 1
        return original(pool_size, draw_size, minimum_matches, portfolio)

    counter_patch = pytest.MonkeyPatch()
    counter_patch.setattr(slow_optimizer, "exact_portfolio_coverage", counted_exact_coverage)
    cache_patch = shard_planner.patch_slow_coverage_oracle_cache()
    try:
        first_coverage = slow_optimizer.exact_portfolio_coverage(
            10, 3, 2, ((1, 2, 4), (2, 3, 5), (1, 5, 6))
        )
        second_coverage = slow_optimizer.exact_portfolio_coverage(
            10, 3, 2, ((9, 25, 31), (15, 21, 31), (8, 21, 25))
        )
    finally:
        cache_patch.undo()
        counter_patch.undo()

    assert first_coverage == second_coverage
    assert calls == 1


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
    assert summary["observed_file_totals"] == [
        ["tests/unit/test_a.py", 7.75],
        ["tests/unit/test_b.py", 2.0],
    ]
    reversed_summary = shard_durations.build_summary(
        list(reversed(events)), shard="shard-2", exit_code=0, limit=1
    )
    assert summary["observed_file_totals"] == reversed_summary["observed_file_totals"]


def test_ci_duration_reader_accepts_new_complete_file_totals_and_old_records(
    tmp_path: Path,
) -> None:
    path = "tests/unit/test_many.py"
    old_path = "tests/unit/test_old_top_file.py"
    runs = [tmp_path / f"run-{run_id}.jsonl" for run_id in (901, 902, 903)]
    for index, destination in enumerate(runs):
        lines: list[str] = []
        for shard in SHARD_IDS:
            record: dict[str, object] = {
                "schema_version": 1,
                "shard": shard,
                "pytest_exit_code": 0,
                "complete": True,
                "file_count": 1 if shard == "shard-1" else 0,
                "files": [
                    {
                        "test_file": old_path,
                        "observed_total_seconds": 1.0 + index,
                        "complete": True,
                    }
                ] if shard == "shard-2" else [],
            }
            if shard == "shard-1":
                record["observed_file_totals"] = [[path, 10.0 + index]]
            lines.append(
                json.dumps(
                    {"run_id": 901 + index, "shard": shard, "record": record},
                    separators=(",", ":"),
                )
            )
        destination.write_text("\n".join(lines) + "\n", encoding="utf-8")

    observed, run_ids, record_count = shard_planner.read_ci_duration_records(runs)

    assert run_ids == [(901, 1), (902, 1), (903, 1)]
    assert record_count == 3 * SHARD_COUNT
    assert observed[path] == [10.0, 11.0, 12.0]
    assert observed[old_path] == [1.0, 2.0, 3.0]


def test_ci_duration_reader_counts_rerun_attempts_as_separate_successful_runs(
    tmp_path: Path,
) -> None:
    path = "tests/unit/test_rerun_file.py"
    record_path = tmp_path / "rerun-attempts.jsonl"
    lines: list[str] = []
    for attempt in (1, 2, 3):
        for shard in SHARD_IDS:
            files = [[path, float(attempt)]] if shard == "shard-1" else []
            record = {
                "schema_version": 1,
                "shard": shard,
                "pytest_exit_code": 0,
                "complete": True,
                "file_count": len(files),
                "files": [],
                "observed_file_totals": files,
            }
            lines.append(
                json.dumps(
                    {
                        "run_id": 910,
                        "run_attempt": attempt,
                        "shard": shard,
                        "record": record,
                    },
                    separators=(",", ":"),
                )
            )
    record_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    observed, run_refs, record_count = shard_planner.read_ci_duration_records([record_path])

    assert run_refs == [(910, 1), (910, 2), (910, 3)]
    assert record_count == 3 * SHARD_COUNT
    assert observed[path] == [1.0, 2.0, 3.0]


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


def test_duration_summary_full_file_totals_stay_below_ci_log_line_limit() -> None:
    events = [
        shard_durations.TimingEvent(
            "tests/unit/long_directory_name_for_ci_duration_records/"
            f"test_file_{index:03d}.py::test_one",
            "call",
            1.0,
        )
        for index in range(300)
    ]

    summary = shard_durations.build_summary(events, shard="shard-1", exit_code=0)
    line = "MSA_BACKEND_TEST_DURATION_JSON=" + json.dumps(
        summary, ensure_ascii=True, separators=(",", ":"), allow_nan=False
    )

    assert len(line.encode("ascii")) < 64 * 1024
    assert summary["file_count"] == 300
    file_totals = summary["observed_file_totals"]
    assert isinstance(file_totals, list)
    assert len(cast(list[object], file_totals)) == 300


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
    assert env["PYTEST_PLUGINS"] == (
        "other.plugin,tools.backend_test_durations,tools.backend_test_shards"
    )
    assert env["MSA_BACKEND_TEST_SHARD"] == "shard-3"
    assert env["MSA_PYTEST_GROUP_KEY"] == "shard-3"
    assert env["BTM1_TEST_ENV"] == "preserved"


def test_integrity_check_emits_per_group_node_manifest(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import json

    monkeypatch.setattr(shard_planner, "CERTIFICATE_FILES", ())
    node_ids = [
        "tests/unit/test_a.py::test_one",
        "tests/unit/test_b.py::test_two",
    ]

    exit_code = shard_planner.check_integrity(
        node_ids=node_ids,
        timing_payload={"timings_seconds": {"tests/unit/test_a.py": 2.0}},
    )

    lines = capsys.readouterr().out.splitlines()
    manifest_lines = [
        line.removeprefix("BACKEND_TEST_NODE_MANIFEST_JSON=")
        for line in lines
        if line.startswith("BACKEND_TEST_NODE_MANIFEST_JSON=")
    ]
    assert exit_code == 0
    assert len(manifest_lines) == 1
    manifest = json.loads(manifest_lines[0])
    assert manifest["collected_node_count"] == 2
    assert manifest["certificate_node_count"] == 0
    assert sum(row["collected_node_count"] for row in manifest["shards"]) == 2
    assert all(len(row["collected_node_ids_sha256"]) == 64 for row in manifest["shards"])


def test_integrity_check_rejects_a_duplicate_collected_node_id(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = "tests/unit/test_duplicate.py"
    monkeypatch.setattr(shard_planner, "CERTIFICATE_FILES", ())

    exit_code = shard_planner.check_integrity(
        node_ids=[f"{path}::test_case", f"{path}::test_case"],
        timing_payload={"timings_seconds": {path: 2.0}},
    )

    output = capsys.readouterr().out
    assert exit_code == 1
    assert "DUPLICATE_COLLECTED_TEST_NODE_IDS=1" in output
    assert "BACKEND_TEST_NODE_MANIFEST_JSON=" not in output
