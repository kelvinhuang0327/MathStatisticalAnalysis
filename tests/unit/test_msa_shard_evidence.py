from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from tools import backend_test_shards
from tools import msa_shard_evidence as evidence

RUN_ID = 123456789
ATTEMPT = 2
JOB_KEY = "backend-shard-2"
JOB_ID = 987654321
TEST_SHA = "a" * 40
PR_HEAD_SHA = "b" * 40


def _wrapper(return_code: int = 0, *, shard: str = "shard-2") -> dict[str, Any]:
    return {
        "schema_version": 1,
        "source": evidence.WRAPPER_SOURCE,
        "status": "READY",
        "execution_id": f"{RUN_ID}:{ATTEMPT}:{shard}:{JOB_KEY}",
        "run_id": RUN_ID,
        "run_attempt": ATTEMPT,
        "job_key": JOB_KEY,
        "job_id": None,
        "shard": shard,
        "return_code": return_code,
        "test_sha": TEST_SHA,
        "pr_head_sha": PR_HEAD_SHA,
        "pr_head_status": "PRESENT",
        "missing_fields": [],
    }


def _metadata(**overrides: object) -> dict[str, object]:
    metadata: dict[str, object] = {
        "run_id": RUN_ID,
        "run_attempt": ATTEMPT,
        "job_key": JOB_KEY,
        "job_id": JOB_ID,
        "test_sha": TEST_SHA,
        "pr_head_sha": PR_HEAD_SHA,
    }
    metadata.update(overrides)
    return metadata


def _count(
    index: int = 0,
    *,
    group_count: int = 1,
    exit_code: int = 0,
    passed: int = 2,
    failed: int = 0,
    skipped: int = 0,
    complete: bool = True,
    reasons: list[str] | None = None,
) -> dict[str, Any]:
    completed = passed + failed + skipped
    return {
        "schema_version": 1,
        "source": "pytest_hooks",
        "group_index": index,
        "group_count": group_count,
        "certificate_group": False,
        "exit_code": exit_code,
        "collected": completed,
        "selected": completed,
        "started": completed,
        "completed": completed,
        "passed": passed,
        "failed": failed,
        "skipped": skipped,
        "errors": 0,
        "collection_errors": 0,
        "xfailed": 0,
        "xpassed": 0,
        "complete": complete,
        "incomplete_reasons": reasons or [],
    }


def _duration(
    *,
    exit_code: int = 0,
    shard: str = "shard-2",
    complete: bool = True,
    missing: int = 0,
    missing_phase_reason_counts: dict[str, int] | None = None,
) -> dict[str, Any]:
    reasons = missing_phase_reason_counts or {
        "setup_skipped_call_missing": 0,
        "setup_failed_call_missing": 0,
        "unexplained": missing,
    }
    return {
        "schema_version": 1,
        "shard": shard,
        "source": "pytest_runtest_logreport",
        "pytest_exit_code": exit_code,
        "complete": complete,
        "node_count": 2,
        "file_count": 1,
        "top_limit": 10,
        "files": [],
        "other_observed_total_seconds": None,
        "observed_total_seconds": 1.25,
        "missing_phase_count": missing,
        "missing_phase_reason_counts": reasons,
        "invalid_report_count": 0,
        "unknown_file_report_count": 0,
    }


def _log(
    wrapper: dict[str, Any] | None = None,
    counts: list[dict[str, Any]] | None = None,
    durations: list[dict[str, Any]] | None = None,
) -> str:
    lines = [
        evidence.COUNT_PREFIX + json.dumps(item, separators=(",", ":"))
        for item in (counts if counts is not None else [_count()])
    ]
    lines.extend(
        evidence.DURATION_PREFIX + json.dumps(item, separators=(",", ":"))
        for item in (durations if durations is not None else [_duration()])
    )
    lines.append(
        evidence.WRAPPER_PREFIX
        + json.dumps(wrapper if wrapper is not None else _wrapper(), separators=(",", ":"))
    )
    return "\n".join(lines)


def test_build_wrapper_record_reads_exact_pr_head_and_keeps_test_sha_separate(
    tmp_path: Path,
) -> None:
    event_path = tmp_path / "event.json"
    event_path.write_text(json.dumps({"pull_request": {"head": {"sha": PR_HEAD_SHA}}}))
    record = evidence.build_wrapper_record(
        "shard-2",
        1,
        {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": str(event_path),
            "GITHUB_RUN_ID": str(RUN_ID),
            "GITHUB_RUN_ATTEMPT": str(ATTEMPT),
            "GITHUB_JOB": JOB_KEY,
            "GITHUB_SHA": TEST_SHA,
        },
    )
    assert record["status"] == "READY"
    assert record["return_code"] == 1
    assert record["job_id"] is None
    assert record["test_sha"] == TEST_SHA
    assert record["pr_head_sha"] == PR_HEAD_SHA
    assert record["execution_id"] == f"{RUN_ID}:{ATTEMPT}:shard-2:{JOB_KEY}"


def test_build_wrapper_record_marks_missing_or_bad_metadata_unknown(tmp_path: Path) -> None:
    event_path = tmp_path / "bad-event.json"
    event_path.write_text("not-json")
    record = evidence.build_wrapper_record(
        "shard-2",
        0,
        {
            "GITHUB_EVENT_NAME": "pull_request",
            "GITHUB_EVENT_PATH": str(event_path),
            "GITHUB_RUN_ID": "0",
            "GITHUB_RUN_ATTEMPT": "oops",
            "GITHUB_JOB": "",
            "GITHUB_SHA": "bad",
        },
    )
    assert record["status"] == "UNKNOWN"
    assert record["execution_id"] is None
    assert set(record["missing_fields"]) == {
        "run_id",
        "run_attempt",
        "job_key",
        "test_sha",
        "pr_head_sha",
    }


def test_actual_shard_wrapper_preserves_exit_and_emits_one_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    launch = tmp_path / "tools" / "run_focused_pytest.sh"
    launch.parent.mkdir()
    launch.write_text("#!/bin/sh\nexit 0\n")
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "unit").mkdir()
    (tmp_path / "tests" / "unit" / "test_case.py").write_text("")
    monkeypatch.setattr(backend_test_shards, "ROOT", tmp_path)
    monkeypatch.setenv("GITHUB_RUN_ID", str(RUN_ID))
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", str(ATTEMPT))
    monkeypatch.setenv("GITHUB_JOB", JOB_KEY)
    monkeypatch.setenv("GITHUB_SHA", TEST_SHA)
    monkeypatch.setenv("GITHUB_EVENT_NAME", "push")

    def run_shard(*args: Any, **kwargs: Any) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(returncode=5)

    monkeypatch.setattr(backend_test_shards.subprocess, "run", run_shard)
    result = backend_test_shards.run_pytest_files(["tests/unit/test_case.py"], shard_id="shard-2")
    output = capsys.readouterr().out.splitlines()
    records = [line for line in output if line.startswith(evidence.WRAPPER_PREFIX)]
    assert result == 5
    assert len(records) == 1
    wrapper = json.loads(records[0][len(evidence.WRAPPER_PREFIX) :])
    assert wrapper["return_code"] == 5
    assert wrapper["shard"] == "shard-2"
    assert wrapper["pr_head_status"] == "NOT_PULL_REQUEST"


def test_non_shard_wrapper_keeps_return_code_without_new_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    launch = tmp_path / "tools" / "run_focused_pytest.sh"
    launch.parent.mkdir()
    launch.write_text("#!/bin/sh\nexit 0\n")
    (tmp_path / "tests" / "unit").mkdir(parents=True)
    (tmp_path / "tests" / "unit" / "test_case.py").write_text("")
    monkeypatch.setattr(backend_test_shards, "ROOT", tmp_path)

    def run_shard(*args: Any, **kwargs: Any) -> SimpleNamespace:
        del args, kwargs
        return SimpleNamespace(returncode=1)

    monkeypatch.setattr(backend_test_shards.subprocess, "run", run_shard)
    result = backend_test_shards.run_pytest_files(["tests/unit/test_case.py"])
    assert result == 1
    assert evidence.WRAPPER_PREFIX not in capsys.readouterr().out


@pytest.mark.parametrize(
    ("wrapper_exit", "child_exit", "count_complete", "expected"),
    [
        (0, 0, True, "PASS"),
        (1, 1, False, "FAIL"),
        (5, 5, False, "FAIL"),
        (0, 5, False, "UNKNOWN"),
        (0, 1, False, "FAIL"),
    ],
)
def test_single_group_exit_and_incomplete_records(
    wrapper_exit: int, child_exit: int, count_complete: bool, expected: str
) -> None:
    count = _count(
        exit_code=child_exit,
        passed=0 if child_exit == 5 else 2 if child_exit == 0 else 1,
        failed=1 if child_exit == 1 else 0,
        skipped=0,
        complete=count_complete,
        reasons=[] if count_complete else ["pytest_selected_no_tests"],
    )
    duration = _duration(
        exit_code=child_exit, complete=count_complete, missing=0 if count_complete else 1
    )
    result = evidence.analyze_job_log(
        _log(_wrapper(wrapper_exit), [count], [duration]),
        _metadata(),
    )
    assert result["status"] == expected
    assert result["wrapper_exit_code"] == wrapper_exit
    assert result["job_id"] == JOB_ID


def test_two_groups_pair_in_order_and_preserve_summary_group_totals() -> None:
    counts = [
        _count(0, group_count=2, passed=2),
        _count(
            1,
            group_count=2,
            exit_code=5,
            passed=0,
            complete=False,
            reasons=["pytest_selected_no_tests"],
        ),
    ]
    durations = [_duration(), _duration(exit_code=5, complete=False, missing=1)]
    result = evidence.analyze_job_log(_log(_wrapper(), counts, durations), _metadata())
    assert result["status"] == "UNKNOWN"
    assert result["group_count"] == 2
    assert result["duration_status"] == "UNKNOWN"
    assert result["groups"] == [
        {
            "group_index": 0,
            "pytest_exit_code": 0,
            "count_complete": True,
            "duration_complete": True,
        },
        {
            "group_index": 1,
            "pytest_exit_code": 5,
            "count_complete": False,
            "duration_complete": False,
        },
    ]


def test_reordered_count_groups_fail_closed_even_when_all_exits_pass() -> None:
    counts = [
        _count(1, group_count=2, passed=2),
        _count(0, group_count=2, passed=2),
    ]
    durations = [_duration(), _duration()]
    result = evidence.analyze_job_log(_log(_wrapper(), counts, durations), _metadata())

    assert result["status"] == "UNKNOWN"
    assert result["duration_status"] == "UNKNOWN"
    assert "count_record_order_invalid" in result["issues"]
    assert "ordered_group_pairing_unavailable" in result["issues"]


def test_reordered_duration_groups_cannot_be_paired_to_counts() -> None:
    counts = [
        _count(0, group_count=2, passed=2),
        _count(
            1,
            group_count=2,
            exit_code=5,
            passed=0,
            complete=False,
            reasons=["pytest_selected_no_tests"],
        ),
    ]
    durations = [_duration(exit_code=5, complete=False, missing=1), _duration()]
    result = evidence.analyze_job_log(_log(_wrapper(), counts, durations), _metadata())

    assert result["status"] == "UNKNOWN"
    assert result["duration_status"] == "UNKNOWN"
    assert "duration_count_exit_mismatch" in result["issues"]


def test_explicit_failure_survives_other_missing_evidence() -> None:
    count = _count(
        exit_code=1,
        passed=1,
        failed=1,
        complete=False,
        reasons=["selected_tests_did_not_all_finish"],
    )
    result = evidence.analyze_job_log(_log(_wrapper(1), [count], []), _metadata())
    assert result["status"] == "FAIL"
    assert result["pytest_status"] == "FAIL"
    assert result["duration_status"] == "UNKNOWN"


@pytest.mark.parametrize(
    ("metadata", "expected_issue"),
    [
        ({"run_attempt": 3}, "identity_mismatch:run_attempt"),
        ({"job_key": "backend-shard-4"}, "identity_mismatch:job_key"),
        ({"test_sha": "c" * 40}, "identity_mismatch:test_sha"),
        ({"pr_head_sha": "d" * 40}, "identity_mismatch:pr_head_sha"),
        ({"job_id": 0}, "numeric_job_id_missing"),
    ],
)
def test_different_or_missing_job_metadata_is_unknown(
    metadata: dict[str, object], expected_issue: str
) -> None:
    result = evidence.analyze_job_log(_log(), _metadata(**metadata))
    assert result["status"] == "UNKNOWN"
    assert expected_issue in result["issues"]


def test_duplicate_missing_truncated_and_malformed_records_are_unknown() -> None:
    wrapper_line = evidence.WRAPPER_PREFIX + json.dumps(_wrapper())
    count_line = evidence.COUNT_PREFIX + json.dumps(_count())
    duration_line = evidence.DURATION_PREFIX + json.dumps(_duration())
    duplicate_wrapper = "\n".join([count_line, duration_line, wrapper_line, wrapper_line])
    assert evidence.analyze_job_log(duplicate_wrapper, _metadata())["status"] == "UNKNOWN"
    assert (
        evidence.analyze_job_log("\n".join([count_line, wrapper_line]), _metadata())["status"]
        == "UNKNOWN"
    )
    assert (
        evidence.analyze_job_log(
            "\n".join([count_line, duration_line, evidence.WRAPPER_PREFIX + "{"]), _metadata()
        )["status"]
        == "UNKNOWN"
    )
    duplicated_json_key = evidence.WRAPPER_PREFIX + '{"run_id":1,"run_id":2}'
    assert evidence.analyze_job_log(duplicated_json_key, _metadata())["status"] == "UNKNOWN"


def test_duplicate_group_index_and_mixed_duration_shard_are_unknown() -> None:
    counts = [_count(0, group_count=2), _count(1, group_count=2)]
    durations = [_duration(), _duration(shard="shard-3")]
    result = evidence.analyze_job_log(_log(_wrapper(), counts, durations), _metadata())
    assert result["status"] == "UNKNOWN"
    assert "duration_shard_mismatch" in result["issues"]


def test_duplicate_group_index_is_unknown() -> None:
    counts = [_count(0, group_count=2), _count(0, group_count=2)]
    durations = [_duration(), _duration()]
    result = evidence.analyze_job_log(_log(_wrapper(), counts, durations), _metadata())
    assert result["status"] == "UNKNOWN"
    assert "count_group_partition_invalid" in result["issues"]


def test_cli_reads_single_job_envelope_without_echoing_log(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    request = {"log_text": _log(), "job_metadata": _metadata()}
    monkeypatch.setattr("sys.stdin", SimpleNamespace(read=lambda: json.dumps(request)))
    exit_code = evidence.main()
    payload = json.loads(capsys.readouterr().out)
    assert exit_code == 0
    assert payload["status"] == "PASS"
    assert "MSA_PYTEST_COUNTS_JSON=" not in json.dumps(payload)


def test_timestamped_github_records_are_accepted_with_unrelated_lines() -> None:
    timestamped_lines = [
        "2026-12-21T15:00:00Z unrelated GitHub log line",
        "2026-12-21T15:00:01.1234567Z unrelated GitHub log line",
    ]
    for line in _log().splitlines():
        timestamped_lines.append("2026-12-21T15:00:02.123Z " + line)

    result = evidence.analyze_job_log("\n".join(timestamped_lines), _metadata())

    assert result["status"] == "PASS"
    assert result["identity_status"] == "MATCH"


@pytest.mark.parametrize(
    ("reason", "expected_issue"),
    [
        ("unexplained", "duration_incomplete"),
        ("setup_failed_call_missing", "duration_incomplete"),
    ],
)
def test_unexplained_or_setup_failed_missing_phase_is_unknown(
    reason: str, expected_issue: str
) -> None:
    reasons = {
        "setup_skipped_call_missing": 0,
        "setup_failed_call_missing": 0,
        "unexplained": 0,
    }
    reasons[reason] = 1
    result = evidence.analyze_job_log(
        _log(durations=[_duration(complete=False, missing=1, missing_phase_reason_counts=reasons)]),
        _metadata(),
    )

    assert result["status"] == "UNKNOWN"
    assert result["duration_status"] == "UNKNOWN"
    assert expected_issue in result["issues"]


def test_explicit_skipped_setup_missing_call_is_complete_even_with_legacy_false_flag() -> None:
    reasons = {
        "setup_skipped_call_missing": 1,
        "setup_failed_call_missing": 0,
        "unexplained": 0,
    }
    result = evidence.analyze_job_log(
        _log(durations=[_duration(complete=False, missing=1, missing_phase_reason_counts=reasons)]),
        _metadata(),
    )

    assert result["status"] == "PASS"
    assert result["duration_status"] == "PASS"
    assert result["groups"][0]["duration_complete"] is True


def test_timestamped_duplicate_wrapper_is_unknown() -> None:
    lines = _log().splitlines()
    wrapper_line = lines[-1]
    timestamped_duplicate = "2026-12-21T15:00:03Z " + wrapper_line

    result = evidence.analyze_job_log(
        "\n".join([*lines, timestamped_duplicate]), _metadata()
    )

    assert result["status"] == "UNKNOWN"
    assert result["issues"] == ["wrapper_record_missing_or_duplicate"]


def test_timestamped_record_with_mismatched_test_sha_is_unknown() -> None:
    wrong_metadata = _metadata(test_sha="c" * 40)
    timestamped_log = "\n".join(
        "2026-12-21T15:00:04Z " + line for line in _log().splitlines()
    )

    result = evidence.analyze_job_log(timestamped_log, wrong_metadata)

    assert result["status"] == "UNKNOWN"
    assert result["identity_status"] == "MISMATCH"
    assert "identity_mismatch:test_sha" in result["issues"]


def test_malformed_timestamp_prefix_is_not_stripped() -> None:
    malformed_log = "\n".join(
        "2026-12-21X15:00:05Z " + line for line in _log().splitlines()
    )

    result = evidence.analyze_job_log(malformed_log, _metadata())

    assert result["status"] == "UNKNOWN"
    assert result["issues"] == ["wrapper_record_missing_or_duplicate"]
