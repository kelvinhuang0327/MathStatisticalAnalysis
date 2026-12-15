from __future__ import annotations

import subprocess
from typing import Any

import pytest
from tools import msa_next_round_check as check

VALID_GUARD = f"CHECK_ONLY={check.ROOT}/.task-data/_scratch/run-guard-20261215 (not claimed)"


def space_ok(code: str) -> str:
    return (
        f"PREVIEW snapshot=INSTANTANEOUS_NOT_RESERVED code={code} available_bytes=10 "
        "reserved_bytes=0 requested_bytes=1 remaining_bytes=10 insufficient_bytes=0 "
        "active_count=0 max_heavy=2 reason=AVAILABLE"
    )


def test_readonly_calls_and_conflicts(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if "preview" in argv:
            return subprocess.CompletedProcess(
                argv, 0, space_ok(argv[argv.index("--code") + 1]), ""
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
                argv, 0, space_ok(argv[argv.index("--code") + 1]), ""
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
        return subprocess.CompletedProcess(argv, 3, "EXISTS=fixture", "")

    monkeypatch.setattr(check.subprocess, "run", run)
    result = check.check_batch(
        check.validate([{"code": "one", "goal": "task", "need_gib": 2}]), "guard"
    )
    assert result[0]["status"] == "DUPLICATE_RUN"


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
            return subprocess.CompletedProcess(argv, 0, space_ok("one") + "\nERROR=bad", "")
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    jobs = check.validate([{"code": "one", "goal": "task", "need_gib": 1}])
    assert check.check_batch(jobs, "guard")[0]["status"] == "UNKNOWN"
