from __future__ import annotations

import io
import json
import math
import os
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable
from contextlib import redirect_stdout
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import pytest
from tools import msa_next_round_check as check
from tools import msa_space_lease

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


def producer_preview_output(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    code: str,
    requested_bytes: int,
    used_bytes: int = 106_496,
    fallback_files: int = 0,
    need_gib: float = 5.0,
    state: str = "EXPIRED",
) -> str:
    lease: msa_space_lease.Lease = {
        "code": "r713r7-rebuild-b-route",
        "need_gib": need_gib,
        "pid": None,
        "created_at": "2026-12-18T00:00:00+08:00",
        "expires_at": "2026-12-18T01:00:00+08:00",
        "paths": [str(tmp_path / "lease-output")],
    }

    def fixed_usage(_lease: msa_space_lease.Lease) -> tuple[int, int]:
        return used_bytes, fallback_files

    monkeypatch.setattr(
        msa_space_lease,
        "_lease_usage",
        fixed_usage,
    )
    available_bytes = requested_bytes * 2
    decision = msa_space_lease.ReservationDecision(
        active_leases=(),
        reserved_gib=0.0,
        available_gib=available_bytes / msa_space_lease.GIB,
        requested_gib=requested_bytes / msa_space_lease.GIB,
        remaining_gib=available_bytes / msa_space_lease.GIB,
        available_bytes=available_bytes,
        reserved_bytes=0,
        requested_bytes=requested_bytes,
        remaining_bytes=available_bytes,
        insufficient_bytes=0,
        max_heavy=2,
        allowed=True,
        reason="AVAILABLE",
    )
    output = io.StringIO()
    with redirect_stdout(output):
        print_preview = cast(
            Callable[
                [
                    str,
                    msa_space_lease.ReservationDecision,
                    list[tuple[msa_space_lease.Lease, str]],
                    bool,
                ],
                None,
            ],
            getattr(msa_space_lease, "_print" + "_preview"),
        )
        print_preview(code, decision, [(lease, state)], False)
    return output.getvalue()


def parse_space_preview(
    stdout: str, code: str, requested_bytes: int | None
) -> dict[str, int | str]:
    parser = cast(
        Callable[[str, str, int | None], dict[str, int | str]],
        getattr(check, "_parse" + "_space_preview"),
    )
    return parser(stdout, code, requested_bytes)


def preview_bytes(argv: list[str]) -> int:
    need = float(argv[argv.index("--need-gib") + 1])
    return math.ceil(need * 1024**3)


def pytest_destinations(worktree: str | None) -> Any:
    function = getattr(check, "_pytest" + "_destinations")
    return function(worktree)


def pytest_capacity(
    profile: str, worktree: str | None, destinations: Any | None = None
) -> dict[str, Any]:
    function = getattr(check, "_" + "pytest_capacity")
    resolved = destinations if destinations is not None else pytest_destinations(worktree)
    return cast(dict[str, Any], function(profile, resolved))


def apply_pytest_projection(
    item: dict[str, Any],
    *,
    pytest_worktree: str | None,
    batch_preview: dict[str, Any] | None,
    destinations: Any | None = None,
) -> None:
    function = getattr(check, "_apply" + "_pytest_projection")
    resolved = destinations if destinations is not None else pytest_destinations(pytest_worktree)
    function(item, destinations=resolved, batch_preview=batch_preview)


def create_pytest_roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    worktree = tmp_path / "candidate"
    temp_root = tmp_path / "system-temp"
    project_root = tmp_path / "project"
    worktree.mkdir()
    temp_root.mkdir()
    project_root.mkdir()
    monkeypatch.setattr(check, "ROOT", project_root)
    monkeypatch.setenv("TMPDIR", str(temp_root))
    return worktree, temp_root, project_root


def full_space_disk_usage(_path: Any) -> Any:
    return SimpleNamespace(total=40 * check.GIB, used=0, free=40 * check.GIB)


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
        {"code": "safe", "goal": "safe", "pytest_profile": "unknown"},
        {"code": "safe", "goal": "safe", "pytest_profile": []},
        {"code": "safe", "goal": "safe", "command": "rm"},
    ],
)
def test_invalid_input_is_refused(job: dict[str, Any]) -> None:
    with pytest.raises(ValueError):
        check.validate([job])


@pytest.mark.parametrize(
    "output_root",
    [
        "",
        ".task-data/_scratch",
        ".task-data/_scratch/../outside",
        ".task-data/_scratch/./job",
        ".task-data/_scratch//job",
        ".task-data/_scratch/job/",
        ".task-data/_scratch/\uff0foutside",
        ".task-data/_scratch/job\nnext",
        ".task-data/_scratch\\job",
        "/.task-data/_scratch/job",
        "other-root/job",
    ],
)
def test_invalid_output_root_is_refused(output_root: str) -> None:
    with pytest.raises(ValueError):
        check.validate([{"code": "one", "goal": "task", "output_root": output_root}])


def _ready_guard_run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
    output = f"CHECK_ONLY={check.ROOT}/.task-data/_scratch/run-guard-20261215 (not claimed)"
    return subprocess.CompletedProcess(argv, 0, output, "")


def _checked_by_code(
    jobs: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> dict[str, dict[str, Any]]:
    monkeypatch.setattr(check.subprocess, "run", _ready_guard_run)
    return {
        item["code"]: item
        for item in check.check_batch(check.validate(jobs), "guard source", batch_space=True)
    }


def test_same_paths_input_changes_from_exact_match_miss_to_overlap_conflict(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    raw_jobs = [
        {
            "code": "parent",
            "goal": "parent output",
            "paths": [".task-data/_scratch/x"],
        },
        {
            "code": "child",
            "goal": "child output",
            "paths": [".task-data/_scratch/x/y"],
        },
    ]
    old_exact_path_counts = Counter(path for job in raw_jobs for path in set(job.get("paths", [])))
    old_exact_conflicts = [
        path for job in raw_jobs for path in job["paths"] if old_exact_path_counts[path] > 1
    ]
    checked = _checked_by_code(raw_jobs, monkeypatch)
    assert old_exact_conflicts == []
    assert checked["parent"]["status"] == "BATCH_CONFLICT"
    assert checked["child"]["status"] == "BATCH_CONFLICT"
    assert "path:OVERLAP" in checked["parent"]["conflicts"]
    assert "path:OVERLAP" in checked["child"]["conflicts"]


@pytest.mark.parametrize(
    "jobs",
    [
        [
            {"code": "one", "goal": "one", "output_root": ".task-data/_scratch/same"},
            {"code": "two", "goal": "two", "output_root": ".task-data/_scratch/same"},
        ],
        [
            {"code": "one", "goal": "one", "output_root": ".task-data/_scratch/x"},
            {"code": "two", "goal": "two", "output_root": ".task-data/_scratch/x/y"},
        ],
        [
            {"code": "one", "goal": "one", "output_root": ".task-data/_scratch/x"},
            {
                "code": "two",
                "goal": "two",
                "paths": [".task-data/_scratch/x/y/result.json"],
            },
        ],
        [
            {
                "code": "one",
                "goal": "one",
                "output_root": ".task-data/_scratch/x/y",
            },
            {"code": "two", "goal": "two", "paths": [".task-data/_scratch/x"]},
        ],
    ],
)
def test_output_root_overlaps_are_symmetric(
    jobs: list[dict[str, Any]], monkeypatch: pytest.MonkeyPatch
) -> None:
    forward = _checked_by_code(jobs, monkeypatch)
    reverse = _checked_by_code(list(reversed(jobs)), monkeypatch)
    assert all(item["status"] == "BATCH_CONFLICT" for item in forward.values())
    assert all(item["status"] == "BATCH_CONFLICT" for item in reverse.values())
    assert all("path:OVERLAP" in item["conflicts"] for item in forward.values())
    assert all("path:OVERLAP" in item["conflicts"] for item in reverse.values())


def test_output_root_does_not_conflict_with_own_paths_or_sibling_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jobs = [
        {
            "code": "one",
            "goal": "one",
            "output_root": ".task-data/_scratch/a/x",
            "paths": [".task-data/_scratch/a/x/result.json"],
        },
        {"code": "two", "goal": "two", "output_root": ".task-data/_scratch/a/x2"},
        {"code": "three", "goal": "three", "output_root": ".task-data/_scratch/b/x"},
    ]
    checked = _checked_by_code(jobs, monkeypatch)
    assert all(item["status"] == "READY" for item in checked.values())
    assert all(not item["conflicts"] for item in checked.values())


def test_output_root_unicode_nfkc_casefold_equivalence_conflicts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jobs = [
        {"code": "one", "goal": "one", "output_root": ".task-data/_scratch/Café"},
        {"code": "two", "goal": "two", "output_root": ".task-data/_scratch/Cafe\u0301"},
    ]
    checked = _checked_by_code(jobs, monkeypatch)
    assert all(item["status"] == "BATCH_CONFLICT" for item in checked.values())


def test_output_root_preflight_is_mocked_and_never_creates_claimed_path(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []
    output_root = ".task-data/_scratch/gx2-must-not-create"

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    def refuse_write(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("batch preview must not write claimed paths")

    monkeypatch.setattr(check.subprocess, "run", run)
    monkeypatch.setattr(Path, "mkdir", refuse_write)
    monkeypatch.setattr(Path, "write_text", refuse_write)
    monkeypatch.setattr(Path, "write_bytes", refuse_write)
    result = check.check_batch(
        check.validate([{"code": "one", "goal": "preview", "output_root": output_root}]),
        "guard",
        batch_space=True,
    )
    assert result[0]["status"] == "READY"
    assert len(calls) == 1
    assert "--check-only" in calls[0]
    assert calls[0][calls[0].index("--output-root") + 1] == str(check.ROOT / output_root)
    assert not any({"acquire", "release", "--execute"} & set(call) for call in calls)


def test_output_root_is_forwarded_and_existing_claim_is_detected_without_path_leak(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    project_root = tmp_path / "project"
    scratch_root = project_root / ".task-data" / "_scratch"
    scratch_root.mkdir(parents=True)
    monkeypatch.setattr(check, "ROOT", project_root)
    monkeypatch.setattr(check, "PYTHON", tmp_path / "python")
    output_root = ".task-data/_scratch/claimed-output"
    absolute_output_root = str(project_root / output_root)
    calls: list[list[str]] = []
    claimed_roots = {absolute_output_root}
    guard_diagnostic = "EXISTS='/Users/fake owner/private folder/output-root-claim'"

    def fake_guard(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if "--output-root" in argv:
            requested_root = argv[argv.index("--output-root") + 1]
            if requested_root in claimed_roots:
                return subprocess.CompletedProcess(argv, 3, guard_diagnostic, "")
        return subprocess.CompletedProcess(
            argv,
            0,
            f"CHECK_ONLY={project_root}/.task-data/_scratch/run-guard-20261218 (not claimed)",
            "",
        )

    monkeypatch.setattr(check.subprocess, "run", fake_guard)
    pytest_snapshot = pytest_destinations(None)

    # The pre-fix command omitted --output-root, so the isolated guard missed this claim.
    legacy_argv = [str(check.PYTHON), "-IB", "-", "duplicate", "--goal", "task", "--check-only"]
    legacy_result = fake_guard(legacy_argv)
    assert legacy_result.returncode == 0

    duplicate = check.check_batch(
        check.validate(
            [
                {
                    "code": "duplicate",
                    "goal": "task",
                    "output_root": output_root,
                }
            ]
        ),
        "isolated guard source",
        pytest_snapshot=pytest_snapshot,
    )[0]
    assert duplicate["guard_exit"] == 3
    assert duplicate["status"] == "DUPLICATE_RUN"
    assert calls[-1][calls[-1].index("--output-root") + 1] == absolute_output_root
    assert duplicate["guard_output"] == "EXISTS=<redacted>"
    assert "/Users/" not in duplicate["guard_output"]

    claimed_roots.clear()
    unclaimed = check.check_batch(
        check.validate(
            [
                {
                    "code": "unclaimed",
                    "goal": "task",
                    "output_root": ".task-data/_scratch/unclaimed-output",
                }
            ]
        ),
        "isolated guard source",
        pytest_snapshot=pytest_snapshot,
    )[0]
    assert unclaimed["status"] == "READY"
    assert calls[-1][calls[-1].index("--output-root") + 1] == str(
        project_root / ".task-data/_scratch/unclaimed-output"
    )

    legacy_job = check.check_batch(
        check.validate([{"code": "legacy", "goal": "task"}]),
        "isolated guard source",
        pytest_snapshot=pytest_snapshot,
    )[0]
    assert legacy_job["status"] == "READY"
    assert "--output-root" not in calls[-1]


def test_batch_space_keeps_output_overlap_conflicts_and_one_aggregate_preview(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if "preview" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                space_ok(check.BATCH_PREVIEW_CODE, preview_bytes(argv)),
                "",
            )
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    jobs = check.validate(
        [
            {
                "code": "root",
                "goal": "batch root",
                "output_root": ".task-data/_scratch/batch",
                "need_gib": 0.25,
            },
            {
                "code": "child",
                "goal": "batch child",
                "paths": [".task-data/_scratch/batch/result.json"],
                "need_gib": 0.25,
            },
        ]
    )
    checked = check.check_batch(jobs, "guard", batch_space=True)
    aggregate = check.check_batch_space(jobs)
    assert [item["status"] for item in checked] == ["BATCH_CONFLICT", "BATCH_CONFLICT"]
    assert aggregate["status"] == "READY"
    assert sum("preview" in call for call in calls) == 1


def test_multiple_overlaps_mark_each_involved_job_without_path_disclosure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    jobs = [
        {"code": "root", "goal": "root", "output_root": ".task-data/_scratch/tree"},
        {"code": "child", "goal": "child", "paths": [".task-data/_scratch/tree/a"]},
        {
            "code": "blocked",
            "goal": "blocked",
            "paths": [".task-data/_scratch/tree/b/result.json"],
        },
        {"code": "clear", "goal": "clear", "output_root": ".task-data/_scratch/elsewhere"},
    ]
    checked = _checked_by_code(jobs, monkeypatch)
    assert checked["root"]["status"] == "BATCH_CONFLICT"
    assert checked["child"]["status"] == "BATCH_CONFLICT"
    assert checked["blocked"]["status"] == "BATCH_CONFLICT"
    assert checked["clear"]["status"] == "READY"
    assert all(
        "path:OVERLAP" in checked[code]["conflicts"] for code in ("root", "child", "blocked")
    )
    assert all(
        ".task-data/_scratch/tree" not in " ".join(item["conflicts"]) for item in checked.values()
    )


def test_path_overlap_keeps_guard_failure_unknown_and_mixed_schema_usable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[list[str]] = []

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append(argv)
        if "blocked" in argv:
            return subprocess.CompletedProcess(argv, 7, "", "guard failed")
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    jobs = check.validate(
        [
            {
                "code": "legacy",
                "goal": "old schema",
                "paths": [".task-data/_scratch/a/b"],
            },
            {
                "code": "blocked",
                "goal": "new schema",
                "output_root": ".task-data/_scratch/a",
                "paths": [".task-data/_scratch/a/result.json"],
            },
        ]
    )
    result = {item["code"]: item for item in check.check_batch(jobs, "guard")}
    assert result["legacy"]["status"] == "BATCH_CONFLICT"
    assert result["blocked"]["status"] == "UNKNOWN"
    assert all("--check-only" in argv for argv in calls)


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


@pytest.mark.parametrize(
    "lease_row",
    [
        "LEASE_USAGE measured need_gib=5.0 used_bytes=106496 used_gib=0.000 FALLBACK_FILES=0",
        "LEASE_USAGE measured need_gib=5.0 used_bytes=106496 used_gib=0.000 FALLBACK_FILES=12",
        "LEASE_USAGE measured need_gib=5.0 used_bytes=6442450944 "
        "used_gib=6.000 OVERRUN FALLBACK_FILES=2",
    ],
)
def test_parse_space_preview_accepts_fallback_files_suffix(lease_row: str) -> None:
    parsed = parse_space_preview(space_ok("one") + lease_row + "\n", "one", 1)
    assert parsed["reason"] == "AVAILABLE"


@pytest.mark.parametrize(
    "lease_row",
    [
        "LEASE_USAGE measured need_gib=5.0 used_bytes=106496 used_gib=0.000 FALLBACK_FILES=",
        "LEASE_USAGE measured need_gib=5.0 used_bytes=106496 used_gib=0.000 FALLBACK_FILES=-1",
        "LEASE_USAGE measured need_gib=5.0 used_bytes=106496 used_gib=0.000 FALLBACK_FILES=0.5",
        "LEASE_USAGE measured need_gib=5.0 used_bytes=106496 used_gib=0.000 "
        "FALLBACK_FILES=1 FALLBACK_FILES=1",
        "LEASE_USAGE measured need_gib=5.0 used_bytes=106496 used_gib=1.000 FALLBACK_FILES=0",
        "LEASE_USAGE measured need_gib=5.0 used_bytes=106496 used_gib=0.000 "
        "FALLBACK_FILES=0 UNKNOWN=1",
        "LEASE_USAGE measured need_gib=5.0 used_bytes=106496 used_gib=0.000 UNKNOWN=1",
    ],
)
def test_parse_space_preview_rejects_malformed_fallback_files_rows(lease_row: str) -> None:
    with pytest.raises(ValueError):
        parse_space_preview(space_ok("one") + lease_row + "\n", "one", 1)


def test_single_item_accepts_real_space_lease_producer_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    requested_bytes = 5 * msa_space_lease.GIB
    output = producer_preview_output(
        monkeypatch,
        tmp_path,
        code="one",
        requested_bytes=requested_bytes,
    )

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "preview" in argv:
            return subprocess.CompletedProcess(argv, 0, output, "")
        return subprocess.CompletedProcess(argv, 0, VALID_GUARD, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    result = check.check_batch(
        check.validate([{"code": "one", "goal": "single preview", "need_gib": 5.0}]),
        "guard",
    )

    assert result[0]["status"] == "READY"
    assert "LEASE_USAGE r713r7-rebuild-b-route need_gib=5.0 used_bytes=106496 " in output
    assert "used_gib=0.000 FALLBACK_FILES=0\n" in output
    assert "MANUAL_CONFIRMATION_REQUIRED r713r7-rebuild-b-route state=EXPIRED\n" in output


@pytest.mark.parametrize("state", ["EXPIRED", "PID_GONE"])
def test_batch_space_accepts_real_space_lease_producer_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, state: str
) -> None:
    requested_bytes = 5 * msa_space_lease.GIB
    output = producer_preview_output(
        monkeypatch,
        tmp_path,
        code=check.BATCH_PREVIEW_CODE,
        requested_bytes=requested_bytes,
        state=state,
    )

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(argv, 0, output, "")

    monkeypatch.setattr(check.subprocess, "run", run)

    result = check.check_batch_space(
        check.validate([{"code": "one", "goal": "batch preview", "need_gib": 5.0}])
    )

    assert result["status"] == "READY"
    assert result["preview_reason"] == "AVAILABLE"
    assert f"MANUAL_CONFIRMATION_REQUIRED r713r7-rebuild-b-route state={state}\n" in output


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
    monkeypatch.setattr(sys, "argv", ["msa_next_round_check.py", str(input_path), "--batch-space"])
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


@pytest.mark.parametrize(
    ("profile", "delta", "expected"),
    [
        ("focused", -1, "INSUFFICIENT_SPACE"),
        ("focused", 0, "READY"),
        ("focused", 1, "READY"),
        ("large_disk", -1, "INSUFFICIENT_SPACE"),
        ("large_disk", 0, "READY"),
        ("large_disk", 1, "READY"),
    ],
)
def test_pytest_capacity_threshold_is_explicit_and_inclusive(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    profile: str,
    delta: int,
    expected: str,
) -> None:
    worktree, _temp_root, _project_root = create_pytest_roots(tmp_path, monkeypatch)
    required = {"focused": 3 * check.GIB, "large_disk": 30 * check.GIB}[profile]
    free = required + delta

    def fake_disk_usage(_path: str | Path) -> Any:
        return SimpleNamespace(total=free, used=0, free=free)

    monkeypatch.setattr(
        check.shutil,
        "disk_usage",
        fake_disk_usage,
    )
    result = pytest_capacity(profile, str(worktree))
    assert result["current_status"] == expected
    assert result["required_free_bytes"] == required
    assert result["projected_status"] == "UNKNOWN"
    assert len(result["destinations"]) == 1
    assert result["destinations"][0]["roots"] == ["checkout", "system_temp"]
    assert str(worktree) not in json.dumps(result)
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "candidate",
        "project",
        "system-temp",
    ]


@pytest.mark.parametrize("tmpdir_value", [None, ""])
def test_pytest_destination_uses_wrapper_default_for_unset_or_empty_tmpdir(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmpdir_value: str | None,
) -> None:
    worktree, temp_root, _project_root = create_pytest_roots(tmp_path, monkeypatch)
    ignored_temp = tmp_path / "ignored-temp"
    ignored_temp.mkdir()
    if tmpdir_value is None:
        monkeypatch.delenv("TMPDIR", raising=False)
    else:
        monkeypatch.setenv("TMPDIR", tmpdir_value)
    monkeypatch.setenv("TEMP", str(ignored_temp))
    monkeypatch.setenv("TMP", str(ignored_temp))

    real_resolve = Path.resolve

    def map_wrapper_default(path: Path, *, strict: bool = False) -> Path:
        if path == Path("/tmp"):
            return temp_root
        return real_resolve(path, strict=strict)

    monkeypatch.setattr(Path, "resolve", map_wrapper_default)
    real_stat = Path.stat
    stat_paths: list[Path] = []

    def record_stat(path: Path, *args: Any, **kwargs: Any) -> Any:
        stat_paths.append(path)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", record_stat)
    monkeypatch.setattr(
        check.shutil,
        "disk_usage",
        full_space_disk_usage,
    )

    snapshot = pytest_destinations(str(worktree))
    result = pytest_capacity("focused", str(worktree), snapshot)
    assert snapshot.reason is None
    assert result["current_status"] == "READY"
    assert any("system_temp" in item.roots for item in snapshot.filesystems)
    assert temp_root in stat_paths
    assert ignored_temp not in stat_paths


def test_pytest_destination_resolves_tmpdir_alias_and_ignores_temp_tmp(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree, _default_temp_root, _project_root = create_pytest_roots(tmp_path, monkeypatch)
    actual_temp = tmp_path / "actual-temp"
    ignored_temp = tmp_path / "ignored-temp"
    actual_temp.mkdir()
    ignored_temp.mkdir()
    alias = tmp_path / "temp-alias"
    alias.symlink_to(actual_temp, target_is_directory=True)
    monkeypatch.setenv("TMPDIR", str(alias))
    monkeypatch.setenv("TEMP", str(ignored_temp))
    monkeypatch.setenv("TMP", str(ignored_temp))
    real_stat = Path.stat
    stat_paths: list[Path] = []

    def record_stat(path: Path, *args: Any, **kwargs: Any) -> Any:
        stat_paths.append(path)
        return real_stat(path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", record_stat)
    monkeypatch.setattr(
        check.shutil,
        "disk_usage",
        full_space_disk_usage,
    )

    snapshot = pytest_destinations(str(worktree))
    result = pytest_capacity("focused", str(worktree), snapshot)
    assert snapshot.reason is None
    assert result["current_status"] == "READY"
    assert actual_temp in stat_paths
    assert alias not in stat_paths
    assert ignored_temp not in stat_paths
    assert str(alias) not in json.dumps(result)
    assert str(actual_temp) not in json.dumps(result)


def test_nonexistent_tmpdir_is_unknown_without_creating_it(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree, _temp_root, _project_root = create_pytest_roots(tmp_path, monkeypatch)
    missing = tmp_path / "missing-temp"
    monkeypatch.setenv("TMPDIR", str(missing))

    snapshot = pytest_destinations(str(worktree))
    result = pytest_capacity("focused", str(worktree), snapshot)
    assert snapshot.reason == "DESTINATION_OBSERVATION_FAILED"
    assert result["current_status"] == "UNKNOWN"
    assert result["projection_reason"] == "DESTINATION_OBSERVATION_FAILED"
    assert not missing.exists()
    assert str(missing) not in json.dumps(result)


def test_pytest_capacity_observation_blocks_create_and_delete_operations(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree, _temp_root, _project_root = create_pytest_roots(tmp_path, monkeypatch)
    operations: list[str] = []

    def blocked(operation: str) -> Callable[..., Any]:
        def fail(*_args: Any, **_kwargs: Any) -> Any:
            operations.append(operation)
            raise AssertionError(f"preview attempted {operation}")

        return fail

    for owner, name in (
        (Path, "mkdir"),
        (Path, "touch"),
        (Path, "open"),
        (Path, "unlink"),
        (Path, "rmdir"),
        (Path, "write_text"),
        (Path, "write_bytes"),
        (os, "mkdir"),
        (os, "unlink"),
        (os, "remove"),
        (tempfile, "mkdtemp"),
        (tempfile, "mkstemp"),
        (tempfile, "NamedTemporaryFile"),
        (tempfile, "TemporaryFile"),
        (check.shutil, "rmtree"),
    ):
        monkeypatch.setattr(owner, name, blocked(name))
    monkeypatch.setattr(
        check.shutil,
        "disk_usage",
        full_space_disk_usage,
    )

    result = pytest_capacity("focused", str(worktree))
    assert result["current_status"] == "READY"
    assert operations == []


@pytest.mark.parametrize("same_device", [True, False])
def test_pytest_destinations_are_deduplicated_only_by_device(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    same_device: bool,
) -> None:
    worktree, temp_root, _project_root = create_pytest_roots(tmp_path, monkeypatch)
    worktree_real = worktree.resolve()
    temp_root_real = temp_root.resolve()
    real_stat = Path.stat

    def fake_stat(path: Path, *args: Any, **kwargs: Any) -> Any:
        original = real_stat(path, *args, **kwargs)
        if path == worktree_real:
            device = 1
        elif path == temp_root_real:
            device = 1 if same_device else 2
        else:
            return original
        return os.stat_result(
            (
                original.st_mode,
                original.st_ino,
                device,
                original.st_nlink,
                original.st_uid,
                original.st_gid,
                original.st_size,
                original.st_atime,
                original.st_mtime,
                original.st_ctime,
            )
        )

    monkeypatch.setattr(Path, "stat", fake_stat)

    def fake_disk_usage(_path: str | Path) -> Any:
        return SimpleNamespace(total=40 * check.GIB, used=0, free=40 * check.GIB)

    monkeypatch.setattr(
        check.shutil,
        "disk_usage",
        fake_disk_usage,
    )
    result = pytest_capacity("focused", str(worktree))
    assert result["current_status"] == "READY"
    if same_device:
        assert result["destinations"] == [
            {
                "roots": ["checkout", "system_temp"],
                "available_bytes": 40 * check.GIB,
                "meets_threshold": True,
            }
        ]
    else:
        assert len(result["destinations"]) == 2


def test_pytest_capacity_is_unknown_when_device_mapping_changes_mid_observation(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree, temp_root, project_root = create_pytest_roots(tmp_path, monkeypatch)
    worktree_real = worktree.resolve()
    temp_root_real = temp_root.resolve()
    project_root_real = project_root.resolve()
    real_stat = Path.stat
    worktree_stat_count = 0

    def remap_worktree_after_measurement(path: Path, *args: Any, **kwargs: Any) -> Any:
        nonlocal worktree_stat_count
        original = real_stat(path, *args, **kwargs)
        if path == worktree_real:
            worktree_stat_count += 1
            device = 11 if worktree_stat_count <= 2 else 12
        elif path in (temp_root_real, project_root_real):
            device = 11
        else:
            return original
        return os.stat_result(
            (
                original.st_mode,
                original.st_ino,
                device,
                original.st_nlink,
                original.st_uid,
                original.st_gid,
                original.st_size,
                original.st_atime,
                original.st_mtime,
                original.st_ctime,
            )
        )

    monkeypatch.setattr(Path, "stat", remap_worktree_after_measurement)
    monkeypatch.setattr(
        check.shutil,
        "disk_usage",
        full_space_disk_usage,
    )

    snapshot = pytest_destinations(str(worktree))
    result = pytest_capacity("focused", str(worktree), snapshot)
    assert snapshot.reason == "DESTINATION_DEVICE_MAPPING_CHANGED"
    assert result["current_status"] == "UNKNOWN"
    assert result["projection_reason"] == "DESTINATION_DEVICE_MAPPING_CHANGED"


def test_projection_reports_insufficient_after_estimate_using_same_snapshot(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree, _temp_root, _project_root = create_pytest_roots(tmp_path, monkeypatch)
    real_stat = Path.stat

    def same_device_stat(path: Path, *args: Any, **kwargs: Any) -> Any:
        original = real_stat(path, *args, **kwargs)
        return os.stat_result(
            (
                original.st_mode,
                original.st_ino,
                17,
                original.st_nlink,
                original.st_uid,
                original.st_gid,
                original.st_size,
                original.st_atime,
                original.st_mtime,
                original.st_ctime,
            )
        )

    monkeypatch.setattr(Path, "stat", same_device_stat)
    available = 4 * check.GIB

    def current_disk_usage(_path: Any) -> Any:
        return SimpleNamespace(total=available, used=0, free=available)

    monkeypatch.setattr(
        check.shutil,
        "disk_usage",
        current_disk_usage,
    )
    destinations = pytest_destinations(str(worktree))
    capacity = pytest_capacity("focused", str(worktree), destinations)
    item: dict[str, Any] = {"code": "task", "pytest_capacity": capacity}
    requested = 2 * check.GIB

    def unexpected_stat(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("projection re-resolved a destination")

    monkeypatch.setattr(Path, "stat", unexpected_stat)
    apply_pytest_projection(
        item,
        pytest_worktree=str(worktree),
        batch_preview={
            "output": space_ok(check.BATCH_PREVIEW_CODE, requested, available_bytes=available),
            "requested_bytes": requested,
            "exit": 0,
        },
        destinations=destinations,
    )
    assert capacity["current_status"] == "READY"
    assert capacity["projected_free_bytes"] == 2 * check.GIB
    assert capacity["projected_status"] == "INSUFFICIENT_SPACE"


def test_pytest_capacity_observation_failure_is_unknown_without_writes(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree, _temp_root, _project_root = create_pytest_roots(tmp_path, monkeypatch)

    def fail_observation(_path: Path) -> Any:
        raise OSError("synthetic statvfs failure")

    monkeypatch.setattr(check.shutil, "disk_usage", fail_observation)
    result = pytest_capacity("focused", str(worktree))
    assert result["current_status"] == "UNKNOWN"
    assert result["projection_reason"] == "DESTINATION_OBSERVATION_FAILED"
    assert str(worktree) not in json.dumps(result)
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "candidate",
        "project",
        "system-temp",
    ]


def test_separate_test_filesystem_cannot_claim_projected_readiness(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree = tmp_path / "candidate"
    temp_root = tmp_path / "system-temp"
    project_root = tmp_path / "project"
    worktree.mkdir()
    temp_root.mkdir()
    project_root.mkdir()
    monkeypatch.setattr(check, "ROOT", project_root)
    monkeypatch.setenv("TMPDIR", str(temp_root))
    worktree_real = worktree.resolve()
    temp_root_real = temp_root.resolve()
    project_root_real = project_root.resolve()
    real_stat = Path.stat

    def fake_stat(path: Path, *args: Any, **kwargs: Any) -> Any:
        original = real_stat(path, *args, **kwargs)
        if path in (project_root_real, worktree_real):
            device = 1
        elif path == temp_root_real:
            device = 2
        else:
            return original
        return os.stat_result(
            (
                original.st_mode,
                original.st_ino,
                device,
                original.st_nlink,
                original.st_uid,
                original.st_gid,
                original.st_size,
                original.st_atime,
                original.st_mtime,
                original.st_ctime,
            )
        )

    monkeypatch.setattr(Path, "stat", fake_stat)

    def fake_usage(_path: str | Path) -> Any:
        return SimpleNamespace(total=40 * check.GIB, used=0, free=40 * check.GIB)

    monkeypatch.setattr(
        check.shutil,
        "disk_usage",
        fake_usage,
    )
    destinations = pytest_destinations(str(worktree))
    capacity = pytest_capacity("focused", str(worktree), destinations)
    item: dict[str, Any] = {"code": "task", "pytest_capacity": capacity}
    requested = check.GIB
    output = space_ok(check.BATCH_PREVIEW_CODE, requested, available_bytes=40 * check.GIB)
    apply_pytest_projection(
        item,
        pytest_worktree=str(worktree),
        batch_preview={"output": output, "requested_bytes": requested, "exit": 0},
        destinations=destinations,
    )
    assert capacity["current_status"] == "READY"
    assert capacity["projected_status"] == "UNKNOWN"
    assert capacity["projection_reason"] == "RESERVATIONS_NOT_ATTRIBUTABLE_TO_EACH_TEST_FILESYSTEM"


def test_pytest_projection_subtracts_reservations_and_batch_once(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree = tmp_path / "candidate"
    temp_root = tmp_path / "system-temp"
    project_root = tmp_path / "project"
    worktree.mkdir()
    temp_root.mkdir()
    project_root.mkdir()
    monkeypatch.setattr(check, "ROOT", project_root)
    monkeypatch.setenv("TMPDIR", str(temp_root))
    real_stat = Path.stat

    def same_device_stat(path: Path, *args: Any, **kwargs: Any) -> Any:
        original = real_stat(path, *args, **kwargs)
        return os.stat_result(
            (
                original.st_mode,
                original.st_ino,
                7,
                original.st_nlink,
                original.st_uid,
                original.st_gid,
                original.st_size,
                original.st_atime,
                original.st_mtime,
                original.st_ctime,
            )
        )

    monkeypatch.setattr(Path, "stat", same_device_stat)
    destinations = pytest_destinations(str(worktree))
    capacity = pytest_capacity("focused", str(worktree), destinations)
    item: dict[str, Any] = {"code": "task", "pytest_capacity": capacity}
    required = 3 * check.GIB
    requested = 2 * check.GIB
    available = required + requested + check.GIB
    reserved = check.GIB
    remaining = available - reserved
    output = (
        f"PREVIEW snapshot=INSTANTANEOUS_NOT_RESERVED code={check.BATCH_PREVIEW_CODE} "
        f"available_bytes={available} reserved_bytes={reserved} "
        f"requested_bytes={requested} remaining_bytes={remaining} "
        "insufficient_bytes=0 active_count=0 max_heavy=2 reason=AVAILABLE\n"
    )
    apply_pytest_projection(
        item,
        pytest_worktree=str(worktree),
        batch_preview={"output": output, "requested_bytes": requested, "exit": 0},
        destinations=destinations,
    )
    assert capacity["projection_reason"] == "BATCH_ESTIMATE_AND_ACTIVE_RESERVATIONS_SUBTRACTED", (
        capacity
    )
    assert capacity["projected_free_bytes"] == required
    assert capacity["projected_status"] == "READY"
    assert capacity["projection_reason"] == "BATCH_ESTIMATE_AND_ACTIVE_RESERVATIONS_SUBTRACTED"


def test_same_input_can_be_guard_ready_but_explicitly_blocked_by_test_capacity(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worktree, _temp_root, _project_root = create_pytest_roots(tmp_path, monkeypatch)
    monkeypatch.setattr(check.subprocess, "run", _ready_guard_run)

    def fake_capacity(_profile: str, _snapshot: Any) -> dict[str, Any]:
        return {
            "profile": "focused",
            "required_free_bytes": 3 * check.GIB,
            "current_status": "INSUFFICIENT_SPACE",
            "destinations": [],
            "projected_status": "UNKNOWN",
            "projection_reason": "BATCH_SPACE_NOT_REQUESTED",
        }

    monkeypatch.setattr(check, "_pytest_capacity", fake_capacity)
    item = check.check_batch(
        check.validate(
            [{"code": "one", "goal": "task", "need_gib": 0.5, "pytest_profile": "focused"}]
        ),
        "guard source",
        pytest_worktree=str(worktree),
    )[0]
    assert item["status"] == "PYTEST_INSUFFICIENT_SPACE"
    assert item["pytest_capacity"]["current_status"] == "INSUFFICIENT_SPACE"


def test_cli_profile_is_opt_in_and_never_emits_candidate_path(
    tmp_path: Any,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worktree, temp_root, project_root = create_pytest_roots(tmp_path, monkeypatch)
    raw_jobs = [
        {"code": "profiled", "goal": "profiled", "need_gib": 0.5, "pytest_profile": "focused"},
        {"code": "plain", "goal": "plain", "need_gib": 0.5},
    ]
    monkeypatch.setattr(
        sys,
        "argv",
        ["msa_next_round_check.py", "-", "--batch-space", "--pytest-worktree", str(worktree)],
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(raw_jobs)))
    monkeypatch.setenv("TMPDIR", str(temp_root))
    real_stat = Path.stat

    def same_device_stat(path: Path, *args: Any, **kwargs: Any) -> Any:
        original = real_stat(path, *args, **kwargs)
        return os.stat_result(
            (
                original.st_mode,
                original.st_ino,
                77,
                original.st_nlink,
                original.st_uid,
                original.st_gid,
                original.st_size,
                original.st_atime,
                original.st_mtime,
                original.st_ctime,
            )
        )

    monkeypatch.setattr(Path, "stat", same_device_stat)

    def fake_disk_usage(_path: str | Path) -> Any:
        return SimpleNamespace(total=40 * check.GIB, used=0, free=40 * check.GIB)

    monkeypatch.setattr(check.shutil, "disk_usage", fake_disk_usage)

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "rev-parse" in argv:
            return subprocess.CompletedProcess(argv, 0, f"{check.ROOT}/.git\n", "")
        if "cat-file" in argv:
            return subprocess.CompletedProcess(argv, 0, "guard source", "")
        if "preview" in argv:
            return subprocess.CompletedProcess(
                argv,
                0,
                space_ok(
                    argv[argv.index("--code") + 1],
                    preview_bytes(argv),
                    available_bytes=40 * check.GIB,
                ),
                "",
            )
        guard_output = (
            f"CHECK_ONLY={check.ROOT}/.task-data/_scratch/run-guard-20261215 (not claimed)"
        )
        return subprocess.CompletedProcess(argv, 0, guard_output, "")

    monkeypatch.setattr(check.subprocess, "run", run)
    assert check.main() == 0
    output = json.loads(capsys.readouterr().out)
    profiled, plain = output["jobs"]
    assert profiled["pytest_capacity"]["projection_reason"] == (
        "BATCH_ESTIMATE_AND_ACTIVE_RESERVATIONS_SUBTRACTED"
    ), (profiled["pytest_capacity"], output["batch_space"])
    assert profiled["status"] == "READY", profiled["pytest_capacity"]
    assert profiled["pytest_capacity"]["current_status"] == "READY"
    assert profiled["pytest_capacity"]["projected_status"] == "READY"
    assert "pytest_capacity" not in plain
    serialized = json.dumps(output)
    assert str(worktree) not in serialized
    assert str(temp_root) not in serialized
    assert str(project_root) not in serialized
    assert profiled["guard_output"] == "CHECK_ONLY=<redacted> (not claimed)"
    assert plain["guard_output"] == "CHECK_ONLY=<redacted> (not claimed)"


def test_profiled_diagnostics_redact_paths_from_single_and_batch_previews(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worktree, temp_root, project_root = create_pytest_roots(tmp_path, monkeypatch)
    monkeypatch.setattr(check.shutil, "disk_usage", full_space_disk_usage)
    sensitive = "/Users/fake person/private folder/secret.txt"
    raw_jobs = [
        {"code": "profiled", "goal": "profiled", "need_gib": 1, "pytest_profile": "focused"},
        {"code": "plain", "goal": "plain", "need_gib": 1},
    ]
    diagnostic_paths = (
        sensitive,
        "/private/var/tmp/private.log",
        f"{project_root}/.task-data/_scratch/run-guard-20261218",
    )
    raw_diagnostics: list[str] = []

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        if "rev-parse" in argv:
            return subprocess.CompletedProcess(argv, 0, f"{project_root}/.git\n", "")
        if "cat-file" in argv:
            return subprocess.CompletedProcess(argv, 0, "guard source", "")
        if "preview" in argv:
            raw_diagnostics.append(
                f"OSError: [Errno 2] no preview for '{sensitive}'\n at /private/var/tmp/private.log"
            )
            return subprocess.CompletedProcess(
                argv,
                2,
                space_ok(argv[argv.index("--code") + 1], preview_bytes(argv)),
                raw_diagnostics[-1],
            )
        guard_output = (
            f"CHECK_ONLY={project_root}/.task-data/_scratch/run-guard-20261218 (not claimed)"
        )
        raw_diagnostics.append(guard_output)
        return subprocess.CompletedProcess(
            argv,
            0,
            guard_output,
            "",
        )

    monkeypatch.setattr(check.subprocess, "run", run)
    for batch in (False, True):
        argv = ["msa_next_round_check.py", "-", "--pytest-worktree", str(worktree)]
        if batch:
            argv.append("--batch-space")
        monkeypatch.setattr(sys, "argv", argv)
        monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps(raw_jobs)))
        assert check.main() == 0
        output = json.loads(capsys.readouterr().out)
        serialized = json.dumps(output)
        raw_path_count = sum(path in "\n".join(raw_diagnostics) for path in diagnostic_paths)
        emitted_path_count = sum(path in serialized for path in diagnostic_paths)
        assert raw_path_count == len(diagnostic_paths)
        assert emitted_path_count == 0
        assert sensitive not in serialized
        assert str(temp_root) not in serialized
        assert "/private/var/tmp/private.log" not in serialized
        assert all(path not in serialized for path in diagnostic_paths)
        assert output["jobs"][0]["pytest_capacity"]["projected_status"] == "UNKNOWN"
        preview = output["batch_space"]["preview"] if batch else output["jobs"][0]["space"]
        assert preview["exit"] == 2
        assert "Errno 2" in preview["output"]
        assert "<redacted>" in preview["output"]


def test_profiled_unexpected_error_uses_safe_summary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    worktree, _temp_root, _project_root = create_pytest_roots(tmp_path, monkeypatch)
    monkeypatch.setattr(
        sys, "argv", ["msa_next_round_check.py", "-", "--pytest-worktree", str(worktree)]
    )
    monkeypatch.setattr(
        sys,
        "stdin",
        io.StringIO(
            json.dumps([{"code": "profiled", "goal": "profiled", "pytest_profile": "focused"}])
        ),
    )

    def run(argv: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
        raise OSError("read failed at /Users/fake person/private folder/secret.txt")

    monkeypatch.setattr(check.subprocess, "run", run)
    assert check.main() == 2
    captured = capsys.readouterr()
    assert captured.err.strip() == "ERROR: OSError"
    assert "/Users/" not in captured.err
    assert "private folder" not in captured.err


def test_path_redaction_preserves_fixed_diagnostics_and_is_opt_in() -> None:
    raw = (
        "errno=2 path='/Users/fake person/secret file'"
        "\npreview=/private/var/tmp/job reason=AVAILABLE"
    )
    safe = getattr(check, "_redact" + "_local_paths")(raw)
    assert safe == "errno=2 path=<redacted>\npreview=<redacted> reason=AVAILABLE"
    assert getattr(check, "_guard" + "_output_for_job")(raw, redact_paths=False) == raw
