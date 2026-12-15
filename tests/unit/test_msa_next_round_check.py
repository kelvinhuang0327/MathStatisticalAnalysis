from __future__ import annotations

import subprocess
from typing import Any

import pytest
from tools import msa_next_round_check as check


def test_readonly_calls_and_conflicts(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if "preview" in argv:
            return subprocess.CompletedProcess(argv, 0, "PREVIEW reason=AVAILABLE", "")
        return subprocess.CompletedProcess(argv, 0, "CHECK_ONLY=/fixture", "")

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
            return subprocess.CompletedProcess(argv, 0, "PREVIEW reason=AVAILABLE", "")
        if "unknown" in argv:
            return subprocess.CompletedProcess(argv, 7, "", "error")
        return subprocess.CompletedProcess(argv, 0, "CHECK_ONLY=/fixture", "")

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
