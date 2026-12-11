"""Safety gates for the read-only worktree collection planner."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import hashlib
import json
import os
import plistlib
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

import pytest

from lottolab.infrastructure import disk_gc_worktree


def _git(path: Path, *args: str) -> str:
    result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(path),
            *args,
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout


def _age_worktree(path: Path, timestamp: float) -> None:
    for current, directories, files in os.walk(path, topdown=True):
        directories[:] = [name for name in directories if name != ".git"]
        for name in [*directories, *files]:
            target = Path(current) / name
            if target.name == ".git":
                continue
            os.utime(target, (timestamp, timestamp), follow_symlinks=False)
    os.utime(path, (timestamp, timestamp), follow_symlinks=False)


def _scenario(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    lsof_output: str = "",
    lsof_returncode: int = 0,
) -> tuple[Path, Path, Path, datetime]:
    global_config = tmp_path / "gitconfig"
    global_config.write_text("")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(global_config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    home = tmp_path / "home"
    launch_agents = home / "Library" / "LaunchAgents"
    launch_agents.mkdir(parents=True)

    repository = tmp_path / "repo"
    remote = tmp_path / "origin.git"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(
        ["git", "init", "--initial-branch=main", str(repository)],
        check=True,
        capture_output=True,
    )
    _git(repository, "config", "user.name", "Test User")
    _git(repository, "config", "user.email", "test@example.invalid")
    (repository / "code.txt").write_text("base\n")
    _git(repository, "add", "code.txt")
    _git(repository, "commit", "-m", "base")
    _git(repository, "remote", "add", "origin", str(remote))
    _git(repository, "push", "--set-upstream", "origin", "main")
    _git(repository, "fetch", "origin")

    candidate = tmp_path / "other-parent" / "candidate"
    candidate.parent.mkdir()
    _git(repository, "worktree", "add", "-b", "candidate", str(candidate), "main")
    now = datetime.now(UTC) + timedelta(hours=1)
    old_time = (now - timedelta(hours=7)).timestamp()
    _age_worktree(repository, old_time)
    _age_worktree(candidate, old_time)

    original_invoke = disk_gc_worktree._invoke

    def system_stub(
        args: Sequence[str], *, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str] | None:
        argv = list(args)
        if argv[0] == "lsof":
            return subprocess.CompletedProcess(argv, lsof_returncode, lsof_output, "")
        if argv[0] == "df":
            return subprocess.CompletedProcess(
                argv,
                0,
                "Filesystem 1024-blocks Used Available Capacity Mounted on\n"
                "/dev/disk1 100 20 80 20% /\n",
                "",
            )
        if argv[0] == "sysctl":
            return subprocess.CompletedProcess(
                argv,
                0,
                "vm.swapusage: total = 1024.00M used = 128.00M free = 896.00M\n",
                "",
            )
        return original_invoke(argv, cwd=cwd)

    monkeypatch.setattr(disk_gc_worktree, "_invoke", system_stub)
    return repository, candidate, home, now


def _candidate_row(plan: dict[str, object], candidate: Path) -> dict[str, object]:
    rows_value = plan["classifications"]
    assert isinstance(rows_value, list)
    rows = cast(list[dict[str, object]], rows_value)
    return next(row for row in rows if row["realpath"] == str(candidate.resolve()))


def _scan(repository: Path, home: Path, now: datetime) -> dict[str, object]:
    return disk_gc_worktree.scan_registered_worktrees(repository, now=now, home=home)


def test_clean_old_pushed_unlocked_worktree_is_candidate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, candidate, home, now = _scenario(tmp_path, monkeypatch)

    plan = _scan(repository, home, now)
    row = _candidate_row(plan, candidate)

    assert plan["classified_count"] == plan["total_registered_worktrees"] == 2
    assert row["category"] == "APPROVE_CANDIDATE"
    assert isinstance(row["allocated_kib"], int)
    assert "st_dev" not in json.dumps(row)


def test_dirty_worktree_is_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository, candidate, home, now = _scenario(tmp_path, monkeypatch)
    (candidate / "code.txt").write_text("changed\n")

    row = _candidate_row(_scan(repository, home, now), candidate)

    assert row["category"] == "HOLD_DIRTY"
    assert isinstance(row["hold_reasons"], list)
    assert "HOLD_DIRTY" in row["hold_reasons"]


def test_any_unpushed_local_branch_commit_holds_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, candidate, home, now = _scenario(tmp_path, monkeypatch)
    _git(repository, "switch", "-c", "unpublished")
    (repository / "unpublished.txt").write_text("private commit\n")
    _git(repository, "add", "unpublished.txt")
    _git(repository, "commit", "-m", "unpublished")

    plan = _scan(repository, home, now)
    row = _candidate_row(plan, candidate)

    assert row["category"] == "HOLD_UNPUSHED_COMMITS"
    remote = plan["remote_verification"]
    assert isinstance(remote, dict)
    assert remote["local_only_branch_commit_count"] == 1


def test_locked_worktree_is_held(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository, candidate, home, now = _scenario(tmp_path, monkeypatch)
    _git(repository, "worktree", "lock", str(candidate))

    row = _candidate_row(_scan(repository, home, now), candidate)

    assert row["locked"] is True
    assert isinstance(row["hold_reasons"], list)
    assert "HOLD_LOCKED" in row["hold_reasons"]


def test_launch_agent_reference_protects_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, candidate, home, now = _scenario(tmp_path, monkeypatch)
    launch_agent = home / "Library" / "LaunchAgents" / "test.plist"
    launch_agent.write_bytes(
        plistlib.dumps({"ProgramArguments": ["/bin/sh", str(candidate.resolve())]})
    )

    row = _candidate_row(_scan(repository, home, now), candidate)

    assert row["category"] == "HOLD_LAUNCHD_PROTECTED"
    assert row["schedule_reference"] == ["LAUNCHD"]


def test_project_schedule_reference_protects_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, candidate, home, now = _scenario(tmp_path, monkeypatch)
    schedule = repository / "schedules" / "daily.yml"
    schedule.parent.mkdir()
    schedule.write_text(f"working_directory: {candidate.resolve()}\n")

    row = _candidate_row(_scan(repository, home, now), candidate)

    assert row["category"] == "HOLD_SCHEDULE_PROTECTED"
    assert row["schedule_reference"] == ["PROJECT"]


def test_recent_clean_modification_is_held(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, candidate, home, now = _scenario(tmp_path, monkeypatch)
    recent = (now - timedelta(hours=2)).timestamp()
    os.utime(candidate / "code.txt", (recent, recent))

    row = _candidate_row(_scan(repository, home, now), candidate)

    assert row["dirty"] is False
    assert row["category"] == "HOLD_RECENT_MODIFICATION"


def test_preserve_receipt_holds_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, candidate, home, now = _scenario(tmp_path, monkeypatch)
    receipt = repository.parent / ".task-data" / "session" / "result.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(
        json.dumps({"worktree": str(candidate.resolve()), "retention_policy": "PRESERVE"})
    )

    row = _candidate_row(_scan(repository, home, now), candidate)

    assert row["category"] == "HOLD_PRESERVE_RECEIPT"
    assert row["preserve_receipt"] is True


def test_missing_launch_agents_directory_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, candidate, home, now = _scenario(tmp_path, monkeypatch)
    launch_agents = home / "Library" / "LaunchAgents"
    launch_agents.rmdir()

    row = _candidate_row(_scan(repository, home, now), candidate)

    assert row["category"] == "HOLD_SCHEDULE_UNVERIFIED"


def test_unavailable_lsof_fails_closed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository, candidate, home, now = _scenario(
        tmp_path, monkeypatch, lsof_returncode=1
    )

    row = _candidate_row(_scan(repository, home, now), candidate)

    assert row["category"] == "HOLD_LSOF_UNVERIFIED"
    assert row["active_process_open"] is None


def test_open_process_holds_worktree(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    candidate_path = str(tmp_path / "other-parent" / "candidate")
    repository, candidate, home, now = _scenario(
        tmp_path,
        monkeypatch,
        lsof_output=f"p123\0f1\0n{candidate_path}/code.txt\0",
    )

    row = _candidate_row(_scan(repository, home, now), candidate)

    assert row["category"] == "HOLD_ACTIVE_PROCESS"
    assert row["active_process_open"] is True


def test_active_workspace_metadata_holds_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, candidate, home, now = _scenario(tmp_path, monkeypatch)
    receipt = repository.parent / ".task-data" / "active" / "result.json"
    receipt.parent.mkdir(parents=True)
    receipt.write_text(
        json.dumps({"worktree": str(candidate.resolve()), "task_lifecycle_state": "IN_PROGRESS"})
    )

    row = _candidate_row(_scan(repository, home, now), candidate)

    assert row["category"] == "HOLD_ACTIVE_WORKSPACE_METADATA"
    assert row["active_workspace_metadata"] is True


def test_oversized_workspace_receipt_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, candidate, home, now = _scenario(tmp_path, monkeypatch)
    receipt = repository.parent / ".task-data" / "session" / "result.json"
    receipt.parent.mkdir(parents=True)
    with receipt.open("wb") as output:
        output.truncate(20 * 1024 * 1024 + 1)

    plan = _scan(repository, home, now)
    row = _candidate_row(plan, candidate)
    scan = plan["workspace_metadata_scan"]
    assert isinstance(scan, dict)

    assert scan["status"] == "UNVERIFIED"
    assert scan["unverified_reason_counts"] == {"FILE_OVER_20_MIB": 1}
    assert row["category"] == "HOLD_WORKSPACE_METADATA_UNVERIFIED"


def test_plan_writer_hashes_canonical_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    repository, _candidate, home, now = _scenario(tmp_path, monkeypatch)
    output = tmp_path / "evidence"

    json_path, markdown_path, plan = disk_gc_worktree.write_worktree_plan(
        repository, output, date_label="20261211", now=now, home=home
    )
    payload = json.loads(json_path.read_text())
    digest = payload.pop("plan_sha256")
    actual = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()

    assert json_path.name == "plan_worktree_20261211.json"
    assert markdown_path.name == "plan_worktree_20261211.md"
    assert digest == actual == plan["plan_sha256"]
    assert "## Authorization draft" in markdown_path.read_text()
