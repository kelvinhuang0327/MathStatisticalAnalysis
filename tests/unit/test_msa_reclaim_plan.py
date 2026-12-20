# ruff: noqa: RUF001

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import cast

import pytest
from tools import msa_delete, msa_reclaim_plan


def _runtime(root: Path) -> msa_delete.Runtime:
    return msa_delete.Runtime(
        repo=root,
        protected_file=root / "tools/protected_paths.txt",
        home=root,
        trash=root / "Trash",
        log_root=root / "delete-log",
        main_checkout=root,
    )


def _decision(
    path: Path, *, allowed: bool, reason: str, size: int | None = None
) -> msa_delete.Decision:
    return msa_delete.Decision(
        allowed, str(path), path, "worktree_remove" if allowed else "none", size, reason
    )


def test_worktree_categories_are_mutually_exclusive_and_cover_every_record(tmp_path: Path) -> None:
    main = tmp_path / "main"
    protected_path = tmp_path / "protected"
    records = [
        (main, None),
        (tmp_path / "locked", "maintenance"),
        (protected_path, None),
        (tmp_path / "delete", None),
        (tmp_path / "salvage", None),
        (tmp_path / "recent", None),
        (tmp_path / "dirty", None),
        (tmp_path / "pr", None),
        (tmp_path / "unpushed", None),
        (tmp_path / "ignored", None),
        (tmp_path / "error", None),
    ]
    protected = msa_delete.ProtectionSnapshot(
        paths=[msa_delete.ProtectedPath(protected_path, "test protected path")]
    )
    reasons = {
        "delete": (True, "safe"),
        "salvage": (False, "worktree 有未提交改動"),
        "recent": (False, "worktree 近期使用，保留"),
        "dirty": (False, "worktree 有未提交改動"),
        "pr": (False, "分支有開啟中的 PR"),
        "unpushed": (False, "worktree 有未推送 commit"),
        "ignored": (False, "Git 忽略但仍留存的項目"),
        "error": (False, "cannot inspect worktree"),
    }

    def preview(path: Path) -> msa_delete.Decision:
        allowed, reason = reasons[path.name]
        return _decision(path, allowed=allowed, reason=reason, size=128 if allowed else None)

    salvage: dict[str, object] = {
        "candidates": [{"path": str(tmp_path / "salvage"), "size": 256}],
        "kept": {},
    }
    result = msa_reclaim_plan.classify_worktrees(
        records,
        main_checkout=main,
        protected=protected,
        delete_preview=preview,
        salvage_preview=salvage,
    )
    assert len(result) == len(records)
    assert {item["category"] for item in result} == {
        "PROTECTED",
        "LOCKED",
        "DELETE_NOW",
        "SALVAGE_NOW",
        "RECENT",
        "DIRTY_NOT_SALVAGEABLE",
        "OPEN_PR",
        "UNPUSHED",
        "IGNORED_ARTIFACTS",
        "ERROR",
    }
    counts = msa_reclaim_plan.count_categories(result, msa_reclaim_plan.WORKTREE_CATEGORIES)
    assert sum(counts.values()) == len(records)
    by_path = {item["path"]: item for item in result}
    assert by_path[str(main)]["category"] == "PROTECTED"
    assert by_path[str(tmp_path / "locked")]["category"] == "LOCKED"
    assert by_path[str(protected_path)]["category"] == "PROTECTED"
    assert by_path[str(tmp_path / "delete")]["category"] == "DELETE_NOW"
    assert by_path[str(tmp_path / "salvage")]["category"] == "SALVAGE_NOW"


def _fake_runner(
    root: Path,
    calls: list[list[str]],
    *,
    fail_source: str | None = None,
) -> msa_reclaim_plan.Runner:
    def run(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        del timeout
        args = list(argv)
        calls.append(args)
        if args[:3] == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(args, 0, "a" * 40 + "\n", "")
        if args[:3] == ["git", "rev-parse", "refs/remotes/origin/main"]:
            return subprocess.CompletedProcess(args, 0, "a" * 40 + "\n", "")
        if args[:3] == ["git", "ls-remote", "origin"]:
            return subprocess.CompletedProcess(args, 0, "a" * 40 + "\trefs/heads/main\n", "")
        if "msa_backup_retention.py" in " ".join(args):
            if fail_source == "retention":
                return subprocess.CompletedProcess(args, 1, "", "retention failed")
            return subprocess.CompletedProcess(args, 0, json.dumps({"rows": []}), "")
        if "msa_scratch_clone_guard.py" in " ".join(args):
            if fail_source == "holders":
                return subprocess.CompletedProcess(args, 1, "", "holders failed")
            list_path = Path(args[args.index("--delete-list") + 1])
            list_path.write_text("", encoding="utf-8")
            return subprocess.CompletedProcess(
                args, 0, 'JSON\n{"items": [], "delete_list": []}\nTABLE\n', ""
            )
        if args[:4] == ["git", "-C", str(root), "worktree"]:
            output = f"worktree {root}\0HEAD {'a' * 40}\0branch refs/heads/main\0\0"
            return subprocess.CompletedProcess(args, 0, output, "")
        return subprocess.CompletedProcess(args, 2, "", f"unexpected command: {args}")

    return run


@pytest.mark.parametrize("fail_source", ["retention", "holders"])
def test_source_subprocess_failure_returns_two_and_is_named(
    tmp_path: Path, fail_source: str
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    output_dir = root / ".task-data/_scratch/run-output"
    output_dir.mkdir(parents=True)
    calls: list[list[str]] = []
    plan, code = msa_reclaim_plan.build_plan(
        output_dir,
        runtime=_runtime(root),
        runner=_fake_runner(root, calls, fail_source=fail_source),
        protection_snapshot=msa_delete.ProtectionSnapshot(),
        delete_preview=lambda path: _decision(path, allowed=True, reason="safe", size=10),
        salvage_preview=lambda _runtime: {"candidates": [], "kept": {}},
        private_size=lambda _path: None,
    )
    assert code == 2
    assert plan["status"] == "PARTIAL"
    assert plan["exit_code"] == 2
    raw_counts = plan["counts"]
    assert isinstance(raw_counts, dict)
    failed_category = "BACKUP_DELETE_NOW" if fail_source == "retention" else "CLONE_DELETE_NOW"
    assert cast(dict[str, object], raw_counts)[failed_category] is None
    raw_failures = plan["failures"]
    assert isinstance(raw_failures, list)
    failures = [
        cast(dict[str, object], failure)
        for failure in cast(list[object], raw_failures)
        if isinstance(failure, dict)
    ]
    assert any(failure["source"] == fail_source for failure in failures)
    assert any(fail_source in str(failure["error"]) for failure in failures)


def test_output_directory_rejects_existing_and_outside_scratch(tmp_path: Path) -> None:
    project = tmp_path / "project"
    scratch = project / ".task-data/_scratch"
    scratch.mkdir(parents=True)
    existing = scratch / "already-there"
    existing.mkdir()
    with pytest.raises(ValueError, match="already exists"):
        msa_reclaim_plan.validate_output_dir(existing, scratch)
    with pytest.raises(ValueError, match=r"below \.task-data/_scratch"):
        msa_reclaim_plan.validate_output_dir(tmp_path / "outside", scratch)


def test_owner_commands_keep_order_absolute_paths_and_no_force(tmp_path: Path) -> None:
    project = tmp_path / "project"
    output_dir = project / ".task-data/_scratch/report"
    commands = msa_reclaim_plan.owner_commands(
        root=project,
        output_dir=output_dir,
        main={"matches_remote_main": False},
        source_statuses={"retention": {"status": "ok"}, "holders": {"status": "ok"}},
        source_failures=[],
        backup_count=1,
        clone_count=2,
        delete_count=1,
        salvage_count=1,
    )
    ordered = [
        "msa_update_main.py",
        "msa_backup_retention.py",
        "worktrees-delete.txt",
        "msa_worktree_salvage.py prepare",
        "--execute --salvage '<prepare 印出的 manifest 絕對路徑>'",
        "empty trash",
    ]
    positions = [commands.index(item) for item in ordered]
    assert positions == sorted(positions)
    assert str(project / ".venv/bin/python") in commands
    assert str(output_dir / "clones.txt") in commands
    assert "--force" not in commands


def test_owner_commands_pause_when_a_source_failed(tmp_path: Path) -> None:
    commands = msa_reclaim_plan.owner_commands(
        root=tmp_path / "project",
        output_dir=tmp_path / "project/.task-data/_scratch/report",
        main={"matches_remote_main": False},
        source_statuses={"retention": {"status": "failed"}},
        source_failures=[{"source": "retention", "error": "stale main"}],
        backup_count=0,
        clone_count=0,
        delete_count=5,
        salvage_count=3,
    )
    assert "msa_update_main.py" in commands
    assert "retention" in commands and "數量不完整" in commands
    assert "完整重跑" in commands
    assert "--execute" not in commands
    assert "prepare" not in commands


def test_build_plan_never_invokes_execute_or_salvage_prepare(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    output_dir = root / ".task-data/_scratch/run-output"
    output_dir.mkdir(parents=True)
    calls: list[list[str]] = []
    plan, code = msa_reclaim_plan.build_plan(
        output_dir,
        runtime=_runtime(root),
        runner=_fake_runner(root, calls),
        protection_snapshot=msa_delete.ProtectionSnapshot(),
        delete_preview=lambda path: _decision(path, allowed=True, reason="safe", size=10),
        salvage_preview=lambda _runtime: {"candidates": [], "kept": {}},
        private_size=lambda _path: None,
    )
    assert code == 0
    assert plan["worktree_total"] == 1
    for args in calls:
        assert "--execute" not in args
        assert "prepare" not in args
