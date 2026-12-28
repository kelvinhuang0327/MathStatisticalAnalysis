"""Safety gates for the read-only worktree collection planner."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import hashlib
import io
import json
import os
import plistlib
import subprocess
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import TextIO, cast

import pytest
from tests.msa_tool_version_support import stub_official_tool_version
from tools import msa_delete

from lottolab.infrastructure import disk_gc_worktree

FIXED_NOW = datetime(2026, 12, 13, 13, 0, tzinfo=UTC)


@pytest.fixture(autouse=True)
def allow_synthetic_cli_version_checks(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_official_tool_version(monkeypatch, msa_delete)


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
    now = FIXED_NOW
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


def _write_large_preserve_receipt(receipt: Path, candidate: Path) -> None:
    chunk_size = 1024 * 1024
    prefix = b'{"padding":"'
    candidate_bytes = str(candidate.resolve()).encode("utf-8")
    with receipt.open("wb") as output:
        output.write(prefix)
        output.write(b" " * (chunk_size - 4 - len(prefix)))
        output.write(b"PRESERVE ")
        output.write(b'","worktree":"')
        padding = (chunk_size - 4 - output.tell() % chunk_size) % chunk_size
        output.write(b" " * padding)
        output.write(candidate_bytes)
        output.write(b'","payload":"')
        remaining = 20 * chunk_size + 1
        filler = b"x" * chunk_size
        while remaining:
            part = filler[: min(len(filler), remaining)]
            output.write(part)
            remaining -= len(part)
        output.write(b'"}\n')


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


def test_unpushed_local_branch_does_not_hold_merged_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, candidate, home, now = _scenario(tmp_path, monkeypatch)
    (candidate / "code.txt").write_text("merged candidate change\n")
    _git(candidate, "add", "code.txt")
    _git(candidate, "commit", "-m", "candidate change")
    _git(repository, "merge", "--no-ff", "candidate", "-m", "merge candidate")
    _git(repository, "push", "origin", "main")
    _git(repository, "fetch", "origin")
    _git(repository, "switch", "-c", "unpublished")
    (repository / "unpublished.txt").write_text("private commit\n")
    _git(repository, "add", "unpublished.txt")
    _git(repository, "commit", "-m", "unpublished")
    unpublished = tmp_path / "unpublished-parent" / "unpublished-worktree"
    unpublished.parent.mkdir()
    _git(repository, "worktree", "add", "--detach", str(unpublished), "unpublished")
    _age_worktree(candidate, (now - timedelta(hours=7)).timestamp())
    _age_worktree(unpublished, (now - timedelta(hours=7)).timestamp())

    plan = _scan(repository, home, now)
    row = _candidate_row(plan, candidate)
    unpublished_row = _candidate_row(plan, unpublished)

    assert row["category"] == "APPROVE_CANDIDATE"
    assert "HOLD_UNPUSHED_COMMITS" not in cast(list[str], row["hold_reasons"])
    assert unpublished_row["category"] == "HOLD_UNPUSHED_COMMITS"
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


def test_large_workspace_receipt_streams_and_preserves_only_named_worktree(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, candidate, home, now = _scenario(tmp_path, monkeypatch)
    unmentioned = tmp_path / "third-parent" / "unmentioned"
    unmentioned.parent.mkdir()
    _git(repository, "worktree", "add", "--detach", str(unmentioned), "main")
    _age_worktree(unmentioned, (now - timedelta(hours=7)).timestamp())
    receipt = repository.parent / ".task-data" / "session" / "result.json"
    receipt.parent.mkdir(parents=True)
    _write_large_preserve_receipt(receipt, candidate)

    plan = _scan(repository, home, now)
    named_row = _candidate_row(plan, candidate)
    unmentioned_row = _candidate_row(plan, unmentioned)
    scan = plan["workspace_metadata_scan"]
    assert isinstance(scan, dict)

    assert scan["status"] == "VERIFIED"
    assert scan["streamed_large_file_count"] == 1
    assert scan["unverified_reason_counts"] == {}
    assert named_row["category"] == "HOLD_PRESERVE_RECEIPT"
    assert named_row["preserve_receipt"] is True
    assert unmentioned_row["category"] == "APPROVE_CANDIDATE"
    assert unmentioned_row["preserve_receipt"] is False


def test_tracked_static_files_are_not_protected_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, candidate, home, now = _scenario(tmp_path, monkeypatch)
    static_data = candidate / "data" / "static.md"
    static_data.parent.mkdir()
    static_data.write_text("tracked static project data\n")
    _git(candidate, "add", "data/static.md")
    _git(candidate, "commit", "-m", "add tracked static file")
    _git(candidate, "push", "origin", "candidate")
    _git(repository, "fetch", "origin")
    _age_worktree(candidate, (now - timedelta(hours=7)).timestamp())

    clean_row = _candidate_row(_scan(repository, home, now), candidate)
    assert clean_row["category"] == "APPROVE_CANDIDATE"
    assert "HOLD_PROTECTED_DATA" not in cast(list[str], clean_row["hold_reasons"])

    local_database = candidate / "session.sqlite3"
    local_database.write_bytes(b"local database fixture")
    scratch_file = candidate / "_scratch" / "notes.json"
    scratch_file.parent.mkdir()
    scratch_file.write_text("temporary data\n")
    _age_worktree(candidate, (now - timedelta(hours=7)).timestamp())

    local_data_row = _candidate_row(_scan(repository, home, now), candidate)
    assert "HOLD_PROTECTED_DATA" in cast(list[str], local_data_row["hold_reasons"])

    local_database.unlink()
    scratch_file.unlink()
    scratch_file.parent.rmdir()
    official_db = repository / "data" / "databases" / "formal.sqlite3"
    official_db.parent.mkdir(parents=True)
    official_db.write_bytes(b"formal database fixture")
    physical_reference = candidate / "formal-copy.bin"
    os.link(official_db, physical_reference)
    _age_worktree(candidate, (now - timedelta(hours=7)).timestamp())

    protected_row = _candidate_row(_scan(repository, home, now), candidate)
    assert "HOLD_PROTECTED_DATA" in cast(list[str], protected_row["hold_reasons"])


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
    markdown = markdown_path.read_text()
    assert "## Authorization draft" in markdown
    assert f"SHA-256 為 `{digest}`" in markdown

    plan["r1_comparison"] = {
        "r1_plan_sha256": "a" * 64,
        "metrics": [{"label": "HOLD_UNPUSHED_COMMITS hits", "r1": 4, "r2": 1, "delta": -3}],
    }
    comparison_markdown = disk_gc_worktree._render_markdown(plan)
    assert "## R1 vs R2" in comparison_markdown
    assert "HOLD_UNPUSHED_COMMITS hits" in comparison_markdown


def test_export_delete_list_includes_only_unheld_unprotected_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repository, approved, home, now = _scenario(tmp_path, monkeypatch)

    merge_pending = tmp_path / "merge-pending-parent" / "merge-pending"
    merge_pending.parent.mkdir()
    _git(repository, "worktree", "add", "-b", "merge-pending", str(merge_pending), "main")
    marker = merge_pending / ".task-data" / "_scratch" / "stage" / "MERGE_PENDING.json"
    marker.parent.mkdir(parents=True)
    marker.write_text('{"status":"MERGE_PENDING"}\n', encoding="utf-8")

    dirty = tmp_path / "dirty-parent" / "dirty"
    dirty.parent.mkdir()
    _git(repository, "worktree", "add", "-b", "dirty", str(dirty), "main")
    (dirty / "code.txt").write_text("dirty\n", encoding="utf-8")

    _git(repository, "switch", "-c", "unpublished")
    (repository / "unpublished.txt").write_text("not pushed\n", encoding="utf-8")
    _git(repository, "add", "unpublished.txt")
    _git(repository, "commit", "-m", "unpublished")
    unpushed = tmp_path / "unpushed-parent" / "unpushed"
    unpushed.parent.mkdir()
    _git(repository, "worktree", "add", "--detach", str(unpushed), "unpublished")

    old_time = (now - timedelta(hours=7)).timestamp()
    for worktree in (repository, approved, merge_pending, dirty, unpushed):
        _age_worktree(worktree, old_time)

    plan = _scan(repository, home, now)
    output_path = tmp_path / "delete-list.txt"
    count = disk_gc_worktree.export_delete_list(plan, output_path)
    rows = cast(list[dict[str, object]], plan["classifications"])

    assert count == 1
    assert output_path.read_text(encoding="utf-8") == f"{approved.resolve()}\n"
    assert _candidate_row(plan, approved)["hold_reasons"] == []
    merge_pending_row = _candidate_row(plan, merge_pending)
    assert merge_pending_row["protected_data"] is True
    assert "HOLD_PROTECTED_DATA" in cast(list[str], merge_pending_row["hold_reasons"])
    assert _candidate_row(plan, dirty)["category"] == "HOLD_DIRTY"
    assert _candidate_row(plan, unpushed)["category"] == "HOLD_UNPUSHED_COMMITS"
    assert all(
        row["realpath"] not in output_path.read_text(encoding="utf-8").splitlines()
        for row in rows
        if row["hold_reasons"]
    )


def test_export_delete_list_writes_empty_file_for_no_eligible_worktrees(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    output_path = tmp_path / "empty-delete-list.txt"

    def empty_plan(
        _repository: Path, _output_directory: Path, *, date_label: str
    ) -> tuple[Path, Path, dict[str, object]]:
        assert date_label == "20261213"
        return (
            tmp_path / "plan.json",
            tmp_path / "plan.md",
            {
                "classifications": [],
                "total_registered_worktrees": 0,
                "classified_count": 0,
                "plan_sha256": "empty-plan",
            },
        )

    monkeypatch.setattr(disk_gc_worktree, "write_worktree_plan", empty_plan)

    status = disk_gc_worktree.main(
        [
            "--repo",
            str(tmp_path / "repo"),
            "--output-dir",
            str(tmp_path / "output"),
            "--date-label",
            "20261213",
            "--export-delete-list",
            str(output_path),
        ]
    )

    assert status == 0
    assert output_path.is_file()
    assert output_path.read_bytes() == b""
    assert '"delete_list_count": 0' in capsys.readouterr().out


def test_exported_delete_list_is_accepted_by_msa_delete_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    targets = [tmp_path / "z-approved-worktree", tmp_path / "a-approved-worktree"]
    for target in targets:
        target.mkdir()
    output_path = tmp_path / "delete-list.txt"
    approved_row: dict[str, object] = {
        "category": "APPROVE_CANDIDATE",
        "hold_reasons": [],
        "protected_data": False,
        "dirty": False,
        "locked": False,
        "remote_state": "HEAD_AND_BRANCH_TIP_REACHABLE_FROM_ADVERTISED_ORIGIN_HEADS",
        "schedule_reference": [],
        "active_process_open": False,
        "preserve_receipt": False,
        "active_workspace_metadata": False,
    }
    plan: dict[str, object] = {
        "classifications": [
            {**approved_row, "realpath": str(targets[0].resolve())},
            {**approved_row, "realpath": str(targets[1].resolve())},
            {**approved_row, "realpath": str(targets[0].resolve())},
        ]
    }
    assert disk_gc_worktree.export_delete_list(plan, output_path) == 2
    assert output_path.read_text(encoding="utf-8") == "".join(
        f"{target.resolve()}\n" for target in sorted(targets, key=lambda item: str(item.resolve()))
    )
    repository = tmp_path / "preview-repository"
    repository.mkdir()
    tools_directory = repository / "tools"
    tools_directory.mkdir()
    (tools_directory / "msa_delete.py").write_text("# synthetic tool\n", encoding="utf-8")
    protected_file = tools_directory / "protected_paths.txt"
    protected_file.write_text("# synthetic protected paths\n", encoding="utf-8")
    home = tmp_path / "preview-home"
    home.mkdir()
    runtime = msa_delete.Runtime(
        repo=repository,
        protected_file=protected_file,
        home=home,
        trash=tmp_path / "trash",
        log_root=tmp_path / "delete-log",
        main_checkout=repository,
    )
    def freshness_success(
        _tool_name: str,
        _args: Sequence[str] | None = None,
        *,
        repo_path: Path | None = None,
        stdout: TextIO | None = None,
        stderr: TextIO | None = None,
    ) -> int:
        return 0

    monkeypatch.setattr(msa_delete, "check_main_freshness", freshness_success)

    def no_worktree_entries(
        _manager: msa_delete.DeleteManager,
    ) -> list[dict[str, str]]:
        return []

    monkeypatch.setattr(msa_delete.DeleteManager, "_worktree_entries", no_worktree_entries)

    def no_recent_use(
        _manager: msa_delete.DeleteManager,
        _target: str,
        *,
        now_ns: int | None = None,
        refresh_conversations: bool = False,
    ) -> msa_delete.RecentUseAssessment:
        del now_ns, refresh_conversations
        return msa_delete.RecentUseAssessment(applicable=False)

    def preview_decision(
        _manager: msa_delete.DeleteManager, raw_target: str
    ) -> msa_delete.Decision:
        return msa_delete.Decision(
            True,
            raw_target,
            Path(raw_target),
            "worktree_remove",
            0,
            "synthetic preview only",
        )

    monkeypatch.setattr(msa_delete, "assess_recent_use", no_recent_use)
    monkeypatch.setattr(msa_delete.DeleteManager, "evaluate", preview_decision)
    output = io.StringIO()

    status = msa_delete.main(
        ["--from-list", str(output_path)],
        runtime=runtime,
        stdin=io.StringIO(""),
        stdout=output,
    )

    assert status == 0
    assert "批次預覽" in output.getvalue()
    assert "2 個唯一項目" in output.getvalue()
    assert "允許 2" in output.getvalue()
    assert "擋下 0" in output.getvalue()
    assert all(target.is_dir() for target in targets)
