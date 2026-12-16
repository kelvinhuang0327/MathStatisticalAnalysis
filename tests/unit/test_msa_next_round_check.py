from __future__ import annotations

import json
import math
import subprocess
import sys
from collections.abc import Callable
from typing import Any

import pytest
from tools import msa_next_round_check as check

VALID_GUARD = f"CHECK_ONLY={check.ROOT}/.task-data/_scratch/run-guard-20261215 (not claimed)"
PREVIEW_MUTATIONS: list[tuple[Callable[[str], str], str]] = [
    (lambda output: output.rstrip("\n"), ""),
    (lambda output: output.replace("reserved_bytes=0", "reserved_bytes=-1"), ""),
    (lambda output: output.replace("remaining_bytes=10000000000", "remaining_bytes=9"), ""),
    (lambda output: output + "LEASE_USAGE truncated\n", ""),
    (lambda output: output, "unexpected stderr"),
]


def space_ok(
    code: str,
    requested_bytes: int = 1,
    *,
    available_bytes: int = 10_000_000_000,
    active_count: int = 0,
    max_heavy: int = 2,
    reason: str = "AVAILABLE",
) -> str:
    remaining_bytes = available_bytes
    insufficient_bytes = max(0, requested_bytes - remaining_bytes)
    return (
        f"PREVIEW snapshot=INSTANTANEOUS_NOT_RESERVED code={code} "
        f"available_bytes={available_bytes} reserved_bytes=0 "
        f"requested_bytes={requested_bytes} remaining_bytes={remaining_bytes} "
        f"insufficient_bytes={insufficient_bytes} active_count={active_count} "
        f"max_heavy={max_heavy} reason={reason}\n"
    )


def preview_bytes(argv: list[str]) -> int:
    need = float(argv[argv.index("--need-gib") + 1])
    return math.ceil(need * 1024**3)


def test_readonly_calls_and_conflicts(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if "preview" in argv:
            return subprocess.CompletedProcess(
                argv, 0, space_ok(argv[argv.index("--code") + 1], preview_bytes(argv)), ""
            )
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    jobs = check.validate(
        [
            {
                "code": "one",
                "goal": "Same task",
                "branch": "codex/one",
                "paths": ["a.py"],
                "need_gib": 2,
            },
            {
                "code": "two",
                "goal": "same_task",
                "branch": "codex/two",
                "paths": ["a.py"],
                "need_gib": 2,
            },
        ]
    )
    result = check.check_batch(jobs, "guard source")
    assert [item["status"] for item in result] == ["BATCH_CONFLICT", "BATCH_CONFLICT"]
    assert len(calls) == 4
    assert all("--check-only" in call or "preview" in call for call in calls)
    assert all(not ({"acquire", "release", "--execute"} & set(call)) for call in calls)


@pytest.mark.parametrize(
    "job",
    [
        {"code": "--release", "goal": "safe"},
        {"code": "safe", "goal": "safe", "paths": ["../secret"]},
        {"code": "safe", "goal": "safe", "paths": ["/absolute"]},
        {"code": "safe", "goal": "safe", "paths": ["."]},
        {"code": "safe", "goal": "safe", "need_gib": float("nan")},
        {"code": "safe", "goal": "safe", "command": "rm"},
    ],
)
def test_invalid_input_is_refused(job: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        check.validate([job])


def test_unknown_guard_and_unreserved_heavy_batch(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "preview" in argv:
            return subprocess.CompletedProcess(
                argv, 0, space_ok(argv[argv.index("--code") + 1], preview_bytes(argv)), ""
            )
        if "unknown" in argv:
            return subprocess.CompletedProcess(argv, 7, "", "error")
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    jobs = check.validate(
        [
            {"code": "one", "goal": "first", "need_gib": 1},
            {"code": "two", "goal": "second", "need_gib": 1},
            {"code": "unknown", "goal": "third"},
        ]
    )
    assert [item["status"] for item in check.check_batch(jobs, "source")] == [
        "RECHECK_BATCH_CAPACITY",
        "RECHECK_BATCH_CAPACITY",
        "UNKNOWN",
    ]


def test_duplicate_guard_not_hidden_by_duplicate_lease(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "preview" in argv:
            return subprocess.CompletedProcess(argv, 3, "truncated", "preview warning")
        return subprocess.CompletedProcess(argv, 3, "EXISTS=fixture", "")

    monkeypatch.setattr(check.subprocess, "run", run)
    result = check.check_batch(
        check.validate([{"code": "one", "goal": "task", "need_gib": 2}]), "guard"
    )
    assert result[0]["status"] == "DUPLICATE_RUN"


def test_negative_remaining_bytes_with_manual_confirmation_is_insufficient_space(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "preview" in argv:
            output = (
                "PREVIEW snapshot=INSTANTANEOUS_NOT_RESERVED code=one "
                "available_bytes=8000000000 reserved_bytes=8903671808 "
                "requested_bytes=1073741824 remaining_bytes=-903671808 "
                "insufficient_bytes=1977413632 active_count=1 max_heavy=2 "
                "reason=INSUFFICIENT_SPACE\n"
                "MANUAL_CONFIRMATION_REQUIRED m2-apfs-readonly-77 state=PID_GONE\n"
            )
            return subprocess.CompletedProcess(argv, 4, output, "")
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    result = check.check_batch(
        check.validate([{"code": "one", "goal": "task", "need_gib": 1}]), "guard"
    )
    assert result[0]["status"] == "INSUFFICIENT_SPACE"


@pytest.mark.parametrize("extra", ["ERROR=bad", "EXISTS=/fixture", "CONTINUING="])
def test_unexpected_output_fails_closed(monkeypatch: pytest.MonkeyPatch, extra: str) -> None:
    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, f"{VALID_GUARD}\n{extra}", "")

    monkeypatch.setattr(check.subprocess, "run", run)
    result = check.check_batch(check.validate([{"code": "one", "goal": "task"}]), "guard")
    assert result[0]["status"] == "UNKNOWN"


def test_continuation_is_forwarded_without_a_shell(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        assert kwargs.get("shell", False) is False
        return subprocess.CompletedProcess(argv, 0, f"CONTINUING=/fixture\n{VALID_GUARD}", "")

    monkeypatch.setattr(check.subprocess, "run", run)
    jobs = check.validate([{"code": "next", "goal": "task", "continue_of": "old"}])
    assert check.check_batch(jobs, "guard")[0]["status"] == "READY"
    assert calls[0][calls[0].index("--continue-of") + 1] == "old"


def test_unexpected_space_output_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "preview" in argv:
            return subprocess.CompletedProcess(
                argv, 0, space_ok("one", preview_bytes(argv)) + "ERROR=bad\n", ""
            )
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    jobs = check.validate([{"code": "one", "goal": "task", "need_gib": 1}])
    assert check.check_batch(jobs, "guard")[0]["status"] == "UNKNOWN"


def test_preview_accepts_lease_usage_with_optional_overrun(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "preview" in argv:
            output = space_ok("one", preview_bytes(argv)) + (
                "LEASE_USAGE active need_gib=1.0 used_bytes=2147483648 "
                "used_gib=2.000 OVERRUN\n"
                "LEASE_USAGE light need_gib=1.0 used_bytes=536870912 "
                "used_gib=0.500\n"
                "MANUAL_CONFIRMATION_REQUIRED active state=PID_GONE\n"
            )
            return subprocess.CompletedProcess(argv, 0, output, "")
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    result = check.check_batch(
        check.validate([{"code": "one", "goal": "task", "need_gib": 1}]), "guard"
    )
    assert result[0]["status"] == "READY"


@pytest.mark.parametrize(("output_change", "stderr"), PREVIEW_MUTATIONS)
def test_truncated_abnormal_or_stderr_preview_fails_closed(
    monkeypatch: pytest.MonkeyPatch,
    output_change: Callable[[str], str],
    stderr: str,
) -> None:
    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "preview" in argv:
            output = output_change(space_ok("one", preview_bytes(argv)))
            return subprocess.CompletedProcess(argv, 0, output, stderr)
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    result = check.check_batch(
        check.validate([{"code": "one", "goal": "task", "need_gib": 1}]), "guard"
    )
    assert result[0]["status"] == "UNKNOWN"


def test_batch_space_uses_one_conservative_aggregate_preview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if "preview" in argv:
            requested = preview_bytes(argv)
            assert argv[argv.index("--code") + 1] == check.BATCH_PREVIEW_CODE
            available_bytes = 1_000_000_000
            single_estimates = [math.ceil(value * 1024**3) for value in (0.30, 0.50, 0.80)]
            assert all(amount < available_bytes for amount in single_estimates)
            assert requested == sum(single_estimates)
            return subprocess.CompletedProcess(
                argv,
                4,
                space_ok(
                    check.BATCH_PREVIEW_CODE,
                    requested,
                    available_bytes=available_bytes,
                    reason="INSUFFICIENT_SPACE",
                ),
                "",
            )
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    jobs = check.validate(
        [
            {"code": "one", "goal": "one", "need_gib": 0.30},
            {"code": "two", "goal": "two", "need_gib": 0.50},
            {"code": "three", "goal": "three", "need_gib": 0.80},
        ]
    )
    checked = check.check_batch(jobs, "guard", batch_space=True)
    aggregate = check.check_batch_space(jobs)
    assert [item["status"] for item in checked] == ["READY", "READY", "READY"]
    assert aggregate["status"] == "INSUFFICIENT_SPACE"
    assert aggregate["requested_bytes"] == sum(
        math.ceil(value * 1024**3) for value in (0.30, 0.50, 0.80)
    )
    assert sum("preview" in call for call in calls) == 1


def test_batch_space_light_jobs_do_not_use_heavy_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if "preview" in argv:
            requested = preview_bytes(argv)
            return subprocess.CompletedProcess(
                argv,
                4,
                space_ok(
                    check.BATCH_PREVIEW_CODE,
                    requested,
                    active_count=2,
                    max_heavy=2,
                    reason="MAX_PARALLEL",
                ),
                "",
            )
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    jobs = check.validate(
        [
            {"code": "one", "goal": "one", "need_gib": 0.30},
            {"code": "two", "goal": "two", "need_gib": 0.50},
            {"code": "zero", "goal": "zero", "need_gib": 0},
        ]
    )
    aggregate = check.check_batch_space(jobs)
    assert aggregate["status"] == "READY"
    assert aggregate["heavy_job_count"] == 0
    assert aggregate["remaining_heavy_slots"] == 0
    assert sum("preview" in call for call in calls) == 1


def test_batch_space_marks_heavy_jobs_over_remaining_slots(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "preview" in argv:
            return subprocess.CompletedProcess(
                argv, 0, space_ok(check.BATCH_PREVIEW_CODE, preview_bytes(argv), active_count=1), ""
            )
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    jobs = check.validate(
        [
            {"code": "one", "goal": "one", "need_gib": 1},
            {"code": "two", "goal": "two", "need_gib": 1},
        ]
    )
    aggregate = check.check_batch_space(jobs)
    assert aggregate["status"] == "MAX_PARALLEL"
    assert aggregate["heavy_capacity"] == "EXCEEDS_REMAINING_SLOTS"
    assert aggregate["heavy_job_count"] == 2
    assert aggregate["remaining_heavy_slots"] == 1


def test_batch_space_without_every_estimate_is_unknown_and_skips_preview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, space_ok(check.BATCH_PREVIEW_CODE), "")

    monkeypatch.setattr(check.subprocess, "run", run)
    jobs = check.validate(
        [
            {"code": "estimated", "goal": "one", "need_gib": 0.25},
            {"code": "unestimated", "goal": "two"},
        ]
    )
    aggregate = check.check_batch_space(jobs)
    assert aggregate["status"] == "UNKNOWN"
    assert aggregate["reason"] == "MISSING_ESTIMATE"
    assert aggregate["unestimated_codes"] == ["unestimated"]
    assert not any("preview" in call for call in calls)


def test_default_cli_output_keeps_original_top_level_protocol(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    input_path = tmp_path / "batch.json"
    input_path.write_text(
        json.dumps([{"code": "one", "goal": "task", "need_gib": 0.5}]),
        encoding="utf-8",
    )
    monkeypatch.setattr(sys, "argv", ["msa_next_round_check.py", str(input_path)])

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "rev-parse" in argv:
            return subprocess.CompletedProcess(argv, 0, f"{check.ROOT}/.git\n", "")
        if "cat-file" in argv:
            return subprocess.CompletedProcess(argv, 0, "guard source", "")
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    assert check.main() == 0
    output = json.loads(capsys.readouterr().out)
    assert set(output) == {"notice", "jobs"}
    assert output["jobs"][0]["status"] == "READY"


def test_batch_space_cli_adds_one_unreserved_snapshot(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    input_path = tmp_path / "batch.json"
    input_path.write_text(
        json.dumps([{"code": "one", "goal": "task", "need_gib": 0.25}]),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        sys, "argv", ["msa_next_round_check.py", str(input_path), "--batch-space"]
    )
    preview_calls = 0

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        nonlocal preview_calls
        if "rev-parse" in argv:
            return subprocess.CompletedProcess(argv, 0, f"{check.ROOT}/.git\n", "")
        if "cat-file" in argv:
            return subprocess.CompletedProcess(argv, 0, "guard source", "")
        if "preview" in argv:
            preview_calls += 1
            return subprocess.CompletedProcess(
                argv,
                0,
                space_ok(check.BATCH_PREVIEW_CODE, preview_bytes(argv)),
                "",
            )
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    assert check.main() == 0
    output = json.loads(capsys.readouterr().out)
    assert output["batch_space"]["status"] == "READY"
    assert output["batch_space"]["snapshot"] == "INSTANTANEOUS_NOT_RESERVED"
    assert preview_calls == 1
