# ruff: noqa: RUF001

from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from collections.abc import Sequence
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import cast

import pytest
from tools import msa_delete, msa_reclaim_plan

FIXED_NOW_2026 = datetime(2026, 12, 22, tzinfo=UTC).timestamp()
FIXED_NOW_2027 = datetime(2027, 12, 22, tzinfo=UTC).timestamp()


def _runtime(root: Path) -> msa_delete.Runtime:
    (root / "tools").mkdir(parents=True, exist_ok=True)
    (root / "tools/protected_paths.txt").touch(exist_ok=True)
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


def test_worktree_delete_precheck_only_requests_salvage_for_blocked_candidate_roots(
    tmp_path: Path,
) -> None:
    runtime = _runtime(tmp_path / "project")
    main = runtime.main_checkout
    assert main is not None
    candidate = runtime.repo / ".task-worktrees/blocked"
    allowed = runtime.repo / ".task-worktrees/allowed"
    outside = tmp_path / "outside"
    protected_path = runtime.repo / ".task-worktrees/protected"
    records = [
        (main, None),
        (runtime.repo / ".task-worktrees/locked", "owner lock"),
        (protected_path, None),
        (allowed, None),
        (candidate, None),
        (outside, None),
    ]
    protected = msa_delete.ProtectionSnapshot(
        paths=[msa_delete.ProtectedPath(protected_path, "fixture protection")]
    )
    calls: list[Path] = []

    def preview(path: Path) -> msa_delete.Decision:
        calls.append(path)
        return _decision(
            path,
            allowed=path == allowed,
            reason="safe" if path == allowed else "kept",
        )

    results, salvage_targets = msa_reclaim_plan._worktree_delete_results(  # pyright: ignore[reportPrivateUsage]
        records,
        runtime=runtime,
        protected=protected,
        delete_preview=preview,
    )

    assert calls == [allowed, candidate, outside]
    assert set(results) == {
        os.path.normpath(str(allowed)),
        os.path.normpath(str(candidate)),
        os.path.normpath(str(outside)),
    }
    assert salvage_targets == [candidate]


def test_salvage_target_timeout_is_error_not_deletable(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path / "project")
    main = runtime.main_checkout
    assert main is not None
    second = tmp_path / "timed-out"
    preview: msa_reclaim_plan.JsonObject = {"candidates": [], "kept": {}}
    errors = {
        os.path.normpath(str(second)): "salvage target check timed out after 1 seconds"
    }
    items = msa_reclaim_plan.classify_worktrees(
        [(main, None), (second, None)],
        main_checkout=main,
        protected=msa_delete.ProtectionSnapshot(),
        delete_preview=lambda path: _decision(path, allowed=False, reason="safe check blocked"),
        salvage_preview=preview,
        salvage_errors=errors,
    )

    assert os.path.normpath(str(second)) in errors
    assert items[1]["category"] == "ERROR"
    assert "timed out" in str(items[1]["reason"])


def test_worktree_status_timeout_is_unknown_and_never_deletable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "worktree"
    path.mkdir()

    def timeout(*_args: object, **_kwargs: object) -> subprocess.CompletedProcess[str]:
        raise subprocess.TimeoutExpired(["git", "status"], 1.0)

    monkeypatch.setattr(msa_reclaim_plan.subprocess, "run", timeout)
    state = msa_reclaim_plan._read_worktree_state(  # pyright: ignore[reportPrivateUsage]
        _runtime(tmp_path / "project"), path, "a" * 40, "codex/test"
    )
    assert state.state_error is not None
    assert "timed out" in state.state_error
    assert state.dirty and state.unpushed


def test_parallel_and_sequential_worktree_prechecks_match(tmp_path: Path) -> None:
    runtime = _runtime(tmp_path / "project")
    main = runtime.main_checkout
    assert main is not None
    safe = runtime.repo / ".task-worktrees/safe"
    dirty = runtime.repo / ".task-worktrees/dirty"
    records = [(main, None), (safe, None), (dirty, None)]

    def preview(path: Path) -> msa_delete.Decision:
        allowed = path == safe
        return _decision(
            path,
            allowed=allowed,
            reason="safe" if allowed else "worktree 有未提交改動",
        )

    sequential = msa_reclaim_plan._worktree_delete_results(  # pyright: ignore[reportPrivateUsage]
        records,
        runtime=runtime,
        protected=msa_delete.ProtectionSnapshot(),
        delete_preview=preview,
        worker_count=1,
    )
    parallel = msa_reclaim_plan._worktree_delete_results(  # pyright: ignore[reportPrivateUsage]
        records,
        runtime=runtime,
        protected=msa_delete.ProtectionSnapshot(),
        delete_preview=preview,
        worker_count=4,
    )
    assert set(sequential[0]) == set(parallel[0])
    assert sequential[1] == parallel[1] == [dirty]

    def decision(
        results: dict[str, msa_delete.Decision | Exception], path: Path
    ) -> msa_delete.Decision:
        value = results[os.path.normpath(str(path))]
        assert isinstance(value, msa_delete.Decision)
        return value

    for path, _lock in records[1:]:
        assert decision(sequential[0], path).allowed == decision(parallel[0], path).allowed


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
        if args[:2] == ["du", "-sk"]:
            return subprocess.CompletedProcess(args, 0, f"1\t{args[-1]}\n", "")
        if args and args[0] == "lsof":
            if fail_source == "scratch":
                return subprocess.CompletedProcess(args, 1, "", "scratch open scan failed")
            sentinels = list((root / ".task-data/_scratch").glob("*/.msa-reclaim-lsof-sentinel"))
            output = "p99\n" + "".join(f"n{path.resolve()}\n" for path in sentinels)
            return subprocess.CompletedProcess(args, 0, output, "")
        return subprocess.CompletedProcess(args, 2, "", f"unexpected command: {args}")

    return run


@pytest.mark.parametrize("fail_source", ["retention", "holders", "scratch"])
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
        now_epoch=FIXED_NOW_2026,
    )
    assert code == 2
    assert plan["status"] == "PARTIAL"
    assert plan["exit_code"] == 2
    raw_counts = plan["counts"]
    assert isinstance(raw_counts, dict)
    failed_category = {
        "retention": "BACKUP_DELETE_NOW",
        "holders": "CLONE_DELETE_NOW",
        "scratch": "SCRATCH_DELETE_NOW",
    }[fail_source]
    assert cast(dict[str, object], raw_counts)[failed_category] is None
    owner_lists = cast(dict[str, dict[str, object]], plan["owner_list_status"])
    failed_list = {
        "retention": "backups",
        "holders": "clones",
        "scratch": "scratch",
    }[fail_source]
    assert owner_lists[failed_list]["status"] == "disabled"
    if fail_source == "holders":
        assert owner_lists["scratch"]["status"] == "disabled"
    if fail_source == "scratch":
        assert owner_lists["clones"]["status"] == "available"
    raw_failures = plan["failures"]
    assert isinstance(raw_failures, list)
    failures = [
        cast(dict[str, object], failure)
        for failure in cast(list[object], raw_failures)
        if isinstance(failure, dict)
    ]
    failure_source = "scratch_lsof" if fail_source == "scratch" else fail_source
    assert any(failure["source"] == failure_source for failure in failures)
    assert any(fail_source in str(failure["error"]) for failure in failures)


def test_context_gh_timeout_retries_once_and_retracts_reused_worktree_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    worktree = root / ".task-worktrees/reused"
    worktree.mkdir(parents=True)
    fresh_worktree = root / ".task-worktrees/fresh"
    fresh_worktree.mkdir(parents=True)
    output_dir = root / ".task-data/_scratch/run-output"
    output_dir.mkdir(parents=True)
    calls: list[list[str]] = []
    target_key = os.path.normpath(str(worktree))
    fresh_key = os.path.normpath(str(fresh_worktree))
    records: list[tuple[Path, str | None]] = [(worktree, None), (fresh_worktree, None)]
    details = {
        target_key: {"HEAD": "b" * 40, "branch": "reused"},
        fresh_key: {"HEAD": "c" * 40, "branch": "fresh"},
    }
    def worktree_snapshot(
        _runner: msa_reclaim_plan.Runner, _root: Path
    ) -> tuple[list[tuple[Path, str | None]], dict[str, dict[str, str]]]:
        return records, details

    def reuse_context(
        _runtime: msa_delete.Runtime,
        _records: Sequence[tuple[Path, str | None]],
        _protected: msa_delete.ProtectionSnapshot,
        *,
        runner: msa_reclaim_plan.Runner,
        now_epoch: float,
        recent: msa_delete.DeleteManager,
    ) -> tuple[str, dict[str, dict[str, object]]]:
        del runner, now_epoch, recent
        return "same-context", {}

    def state_fingerprint(path: Path, *_args: object, **_kwargs: object) -> str:
        return "fp-reused" if path == worktree else "fp-main"

    monkeypatch.setattr(msa_reclaim_plan, "_worktree_snapshot", worktree_snapshot)
    monkeypatch.setattr(msa_reclaim_plan, "_worktree_reuse_context", reuse_context)
    monkeypatch.setattr(msa_reclaim_plan, "_worktree_state_fingerprint", state_fingerprint)
    context_calls = 0

    def timed_out_context(*_args: object, **_kwargs: object) -> object:
        nonlocal context_calls
        context_calls += 1
        return SimpleNamespace(
            protections=msa_delete.ProtectionSnapshot(
                gh_error="gh pr list timed out after 30 seconds"
            )
        )

    monkeypatch.setattr(msa_reclaim_plan, "_build_worktree_context", timed_out_context)
    previous: msa_reclaim_plan.JsonObject = {
        "worktree_reuse_context": "same-context",
        "items": [
            {
                "path": str(worktree),
                "category": "DELETE_NOW",
                "state_fingerprint": "fp-reused",
                "reason": "previous safe result",
            }
        ],
    }

    plan, code = msa_reclaim_plan.build_plan(
        output_dir,
        runtime=_runtime(root),
        runner=_fake_runner(root, calls),
        protection_snapshot=msa_delete.ProtectionSnapshot(),
        previous_plan=previous,
        delete_preview=None,
        salvage_preview=lambda _runtime: {"candidates": [], "kept": {}},
        private_size=lambda _path: None,
        now_epoch=FIXED_NOW_2026,
    )

    assert code == 2
    assert context_calls == 2
    sources = cast(dict[str, object], plan["sources"])
    context_status = cast(dict[str, object], sources["worktree_context"])
    salvage_status = cast(dict[str, object], sources["salvage"])
    assert context_status["status"] == "failed"
    assert "timed out" in str(context_status["reason"])
    assert salvage_status["status"] == "not_run"
    item = next(
        row
        for row in cast(list[dict[str, object]], plan["items"])
        if row.get("path") == str(worktree)
    )
    assert item["category"] == "ERROR"
    list_statuses = cast(dict[str, dict[str, object]], plan["owner_list_status"])
    assert list_statuses["worktrees"]["status"] == "disabled"
    assert list_statuses["salvage"]["status"] == "disabled"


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
        source_statuses={
            "retention": {"status": "ok"},
            "holders": {"status": "ok"},
            "stale_previews": {"status": "ok"},
            "scratch": {"status": "ok"},
            "worktrees": {"status": "ok"},
            "protection_snapshot": {"status": "ok"},
            "worktree_context": {"status": "ok"},
            "salvage": {"status": "ok"},
        },
        source_failures=[],
        backup_count=1,
        clone_count=2,
        delete_count=1,
        salvage_count=1,
        scratch_count=0,
        stale_preview_count=0,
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


def test_owner_commands_pause_worktree_lists_when_protection_fails(tmp_path: Path) -> None:
    commands = msa_reclaim_plan.owner_commands(
        root=tmp_path / "project",
        output_dir=tmp_path / "project/.task-data/_scratch/report",
        main={"matches_remote_main": False},
        source_statuses={
            "retention": {"status": "ok"},
            "holders": {"status": "ok"},
            "stale_previews": {"status": "ok"},
            "scratch": {"status": "ok"},
            "worktrees": {"status": "ok"},
            "protection_snapshot": {"status": "failed", "reason": "product path scan timeout"},
            "worktree_context": {"status": "not_run", "reason": "protection source failed"},
            "salvage": {"status": "not_run", "reason": "protection source failed"},
        },
        source_failures=[
            {"source": "worktree_protection", "error": "product path scan timeout"}
        ],
        backup_count=1,
        clone_count=1,
        delete_count=None,
        salvage_count=None,
        scratch_count=1,
        stale_preview_count=0,
    )
    assert "保護來源逾時" not in commands
    assert "worktree 刪除清單停用" in commands
    assert "salvage 清單停用" in commands
    assert "msa_backup_retention.py --execute" in commands
    assert "clones.txt" in commands
    assert "scratch-delete.txt" in commands
    assert "msa_worktree_salvage.py prepare" not in commands


def test_owner_commands_keep_independent_lists_when_retention_fails(tmp_path: Path) -> None:
    project = tmp_path / "project"
    output_dir = project / ".task-data/_scratch/report"
    commands = msa_reclaim_plan.owner_commands(
        root=project,
        output_dir=output_dir,
        main={"matches_remote_main": True},
        source_statuses={
            "retention": {"status": "failed"},
            "holders": {"status": "ok"},
            "scratch": {"status": "ok"},
            "worktrees": {"status": "ok"},
            "protection_snapshot": {"status": "ok"},
            "worktree_context": {"status": "ok"},
            "salvage": {"status": "ok"},
            "stale_previews": {"status": "ok"},
        },
        source_failures=[{"source": "retention", "error": "stale main"}],
        backup_count=None,
        clone_count=2,
        delete_count=1,
        salvage_count=1,
        scratch_count=3,
        stale_preview_count=0,
    )

    assert "備份清單停用" in commands
    assert "msa_backup_retention.py --execute" not in commands
    assert "clones.txt" in commands
    assert "worktrees-delete.txt" in commands
    assert "scratch-delete.txt" in commands
    assert "msa_worktree_salvage.py prepare" in commands


@pytest.mark.parametrize(
    ("failed_source", "disabled_lists"),
    [
        ("holders", {"clones", "scratch"}),
        ("scratch", {"scratch"}),
        ("salvage", {"salvage"}),
        ("protection_snapshot", {"worktrees", "salvage"}),
        ("worktrees", {"worktrees", "salvage"}),
        ("stale_previews", {"stale_previews"}),
    ],
)
def test_source_dependencies_disable_only_their_owner_lists(
    failed_source: str, disabled_lists: set[str]
) -> None:
    sources: msa_reclaim_plan.JsonObject = {
        "retention": {"status": "ok"},
        "holders": {"status": "ok"},
        "scratch": {"status": "ok"},
        "worktrees": {"status": "ok"},
        "protection_snapshot": {"status": "ok"},
        "worktree_context": {"status": "ok"},
        "salvage": {"status": "ok"},
        "stale_previews": {"status": "ok"},
    }
    sources[failed_source] = {"status": "failed", "reason": "synthetic source failure"}
    failures = [{"source": failed_source, "error": "synthetic source failure"}]
    actual_disabled = {
        list_name
        for list_name in msa_reclaim_plan.LIST_SOURCE_DEPENDENCIES
        if msa_reclaim_plan.list_unavailable_reason(list_name, sources, failures) is not None
    }
    assert actual_disabled == disabled_lists


def test_stale_preview_list_uses_official_inspection_and_private_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    preview_path = root / "data/databases/lottolab-preview.sqlite3"
    preview_path.parent.mkdir(parents=True)
    preview_path.write_bytes(b"preview")
    observed: list[Path] = []

    def inspect(directory: Path) -> list[SimpleNamespace]:
        assert directory == root / "data/databases"
        return [
            SimpleNamespace(
                path=preview_path,
                stale=True,
                size=7,
                reason="creator pid is gone; not open",
            ),
            SimpleNamespace(
                path=preview_path.with_name("keep.sqlite3"),
                stale=False,
                size=9,
                reason="a process has it open",
            ),
        ]

    monkeypatch.setattr(msa_reclaim_plan.msa_merge, "_inspect_previews", inspect)
    rows = msa_reclaim_plan._stale_preview_items(  # pyright: ignore[reportPrivateUsage]
        root, lambda path: observed.append(path) or 5
    )
    assert len(rows) == 1
    assert rows[0]["path"] == str(preview_path)
    assert rows[0]["logical_bytes"] == 7
    assert rows[0]["private_bytes"] == 5
    assert rows[0]["category"] == "STALE_PREVIEW_DELETE_NOW"
    assert observed == [preview_path]
    output_dir = root / ".task-data/_scratch/report"
    output_dir.mkdir(parents=True)
    source_statuses: msa_reclaim_plan.JsonObject = {}
    for source in (
            "retention",
            "holders",
            "scratch",
            "worktrees",
            "protection_snapshot",
            "worktree_context",
            "salvage",
            "stale_previews",
    ):
        source_statuses[source] = {"status": "ok"}
    plan: msa_reclaim_plan.JsonObject = {
        "items": rows,
        "counts": {
            "STALE_PREVIEW_DELETE_NOW": 1,
            "BACKUP_DELETE_NOW": 0,
            "CLONE_DELETE_NOW": 0,
            "DELETE_NOW": 0,
            "SALVAGE_NOW": 0,
        },
        "project_root": str(root),
        "main_checkout": {"matches_remote_main": True},
        "sources": source_statuses,
        "failures": [],
        "owner_list_status": {
            name: {"status": "available"}
            for name in msa_reclaim_plan.LIST_SOURCE_DEPENDENCIES
        },
        "scratch_delete_count": 0,
        "scratch_only": False,
    }
    msa_reclaim_plan.write_outputs(output_dir, plan)
    detail = (output_dir / "stale-preview-details.txt").read_text(encoding="utf-8")
    assert str(preview_path) in detail
    assert "獨占=5 B" in detail
    assert "檔案大小=7 B" in detail


def test_worktree_cache_rechecks_error_and_every_state_change(tmp_path: Path) -> None:
    path = tmp_path / "worktree"
    path.mkdir()
    tracked = path / "tracked.txt"
    tracked.write_text("before", encoding="utf-8")
    context = "same protections and remote refs"

    def fingerprint(head: str = "head-a", branch: str = "branch-a") -> str | None:
        return msa_reclaim_plan._worktree_state_fingerprint(  # pyright: ignore[reportPrivateUsage]
            path,
            head,
            branch,
            None,
            recent=False,
            recent_error=None,
            busy_branch=False,
        )

    base = fingerprint()
    assert base is not None
    cached: msa_reclaim_plan.JsonObject = {
        "path": str(path),
        "category": "DELETE_NOW",
        "state_fingerprint": base,
    }

    def reusable(current: str | None) -> bool:
        return (
            msa_reclaim_plan._reusable_worktree_item(  # pyright: ignore[reportPrivateUsage]
                cached,
                current,
                previous_context=context,
                current_context=context,
            )
            is not None
        )

    assert reusable(fingerprint())
    (path / "new.txt").write_text("new", encoding="utf-8")
    assert not reusable(fingerprint())
    changed_file = fingerprint()
    tracked.write_text("modified content", encoding="utf-8")
    assert changed_file is not None and not reusable(fingerprint())
    assert not reusable(fingerprint(head="head-b"))
    assert not reusable(fingerprint(branch="branch-b"))
    cached["category"] = "ERROR"
    cached["state_fingerprint"] = fingerprint()
    assert not reusable(fingerprint())


@pytest.mark.parametrize("change", ["new-file", "modify-file", "commit", "branch"])
def test_build_plan_reuses_only_an_unchanged_worktree(
    tmp_path: Path, change: str
) -> None:
    root = tmp_path / "project"
    worktree = root / ".task-worktrees/fixture"
    worktree.mkdir(parents=True)
    (worktree / "tracked.txt").write_text("before", encoding="utf-8")
    scratch = root / ".task-data/_scratch"
    scratch.mkdir(parents=True)
    state = {"head": "b" * 40, "branch": "refs/heads/fixture"}
    delete_calls: list[Path] = []

    def run(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        del cwd, timeout
        if argv[:3] == ["git", "rev-parse", "HEAD"]:
            return subprocess.CompletedProcess(argv, 0, "a" * 40 + "\n", "")
        if argv[:3] == ["git", "rev-parse", "refs/remotes/origin/main"]:
            return subprocess.CompletedProcess(argv, 0, "a" * 40 + "\n", "")
        if argv[:3] == ["git", "ls-remote", "origin"]:
            return subprocess.CompletedProcess(argv, 0, "a" * 40 + "\trefs/heads/main\n", "")
        if argv[:4] == ["git", "-C", str(root), "worktree"]:
            output = (
                f"worktree {root}\0HEAD {'a' * 40}\0branch refs/heads/main\0\0"
                f"worktree {worktree}\0HEAD {state['head']}\0branch {state['branch']}\0\0"
            )
            return subprocess.CompletedProcess(argv, 0, output, "")
        if "for-each-ref" in argv:
            return subprocess.CompletedProcess(argv, 0, "refs/remotes/origin/main " + "a" * 40, "")
        if "msa_backup_retention.py" in " ".join(argv):
            return subprocess.CompletedProcess(argv, 0, json.dumps({"rows": []}), "")
        if "msa_scratch_clone_guard.py" in " ".join(argv):
            list_path = Path(argv[argv.index("--delete-list") + 1])
            list_path.write_text("", encoding="utf-8")
            return subprocess.CompletedProcess(
                argv, 0, 'JSON\n{"items": [], "delete_list": []}\nTABLE\n', ""
            )
        if argv[:2] == ["du", "-sk"]:
            return subprocess.CompletedProcess(argv, 0, f"1\t{argv[-1]}\n", "")
        if argv and argv[0] == "lsof":
            sentinels = list(scratch.glob("*/.msa-reclaim-lsof-sentinel"))
            output = "p99\n" + "".join(f"n{path.resolve()}\n" for path in sentinels)
            return subprocess.CompletedProcess(argv, 0, output, "")
        return subprocess.CompletedProcess(argv, 2, "", f"unexpected command: {argv}")

    def delete_preview(path: Path) -> msa_delete.Decision:
        delete_calls.append(path)
        return _decision(path, allowed=True, reason="safe", size=10)

    def build(
        output_name: str, previous: msa_reclaim_plan.JsonObject | None = None
    ) -> msa_reclaim_plan.JsonObject:
        output_dir = scratch / output_name
        output_dir.mkdir()
        plan, code = msa_reclaim_plan.build_plan(
            output_dir,
            runtime=_runtime(root),
            protection_snapshot=msa_delete.ProtectionSnapshot(),
            previous_plan=previous,
            runner=run,
            delete_preview=delete_preview,
            salvage_preview=lambda _runtime: {"candidates": [], "kept": {}},
            private_size=lambda _path: None,
            now_epoch=FIXED_NOW_2026,
        )
        assert code == 0, plan["failures"]
        return plan

    first = build("first")
    second = build("second", first)
    assert len(delete_calls) == 1
    sources = cast(dict[str, object], second["sources"])
    reused = cast(dict[str, object], sources["worktree_context"])
    assert reused["reused_count"] == 1

    if change == "new-file":
        (worktree / "new.txt").write_text("new", encoding="utf-8")
    elif change == "modify-file":
        (worktree / "tracked.txt").write_text("after!", encoding="utf-8")
    elif change == "commit":
        state["head"] = "c" * 40
    else:
        state["branch"] = "refs/heads/other"

    build("third", second)
    assert len(delete_calls) == 2


def test_adaptive_worker_count_reduces_parallelism_under_load() -> None:
    assert msa_reclaim_plan.adaptive_worker_count(8, load_1m=2, cpu_count=8) == 8
    assert msa_reclaim_plan.adaptive_worker_count(8, load_1m=8, cpu_count=8) == 4
    assert msa_reclaim_plan.adaptive_worker_count(8, load_1m=16, cpu_count=8) == 2


def test_worktree_fingerprints_batch_50_paths_with_bounded_concurrency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    main = tmp_path / "main"
    protected_path = tmp_path / "protected"
    locked_path = tmp_path / "locked"
    records: list[tuple[Path, str | None]] = [
        (tmp_path / f"worktree-{index:02d}", None) for index in range(50)
    ]
    records.extend(((main, None), (protected_path, None), (locked_path, "owner lock")))
    details = {
        os.path.normpath(str(path)): {"HEAD": f"{index:040x}", "branch": f"branch-{index}"}
        for index, (path, _lock_reason) in enumerate(records)
    }
    extras = {
        key: {"recent": False, "recent_error": None, "busy_branch": False}
        for key in details
    }
    protected = msa_delete.ProtectionSnapshot(
        paths=[msa_delete.ProtectedPath(protected_path, "synthetic protected path")]
    )
    active = 0
    maximum = 0
    call_count = 0
    lock = threading.Lock()

    def fingerprint(path: Path, *_args: object, **_kwargs: object) -> str:
        nonlocal active, maximum, call_count
        with lock:
            active += 1
            call_count += 1
            maximum = max(maximum, active)
        try:
            time.sleep(0.005)
            return f"fingerprint:{path.name}"
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(msa_reclaim_plan, "_worktree_state_fingerprint", fingerprint)
    result = msa_reclaim_plan._worktree_state_fingerprints(  # pyright: ignore[reportPrivateUsage]
        records,
        main_checkout=main,
        record_details=details,
        extras_by_path=extras,
        protected=protected,
        reuse_context_available=True,
        worker_count=6,
    )

    assert call_count == 50
    assert 1 < maximum <= 6
    assert len(result) == 53
    assert result[os.path.normpath(str(main))] is None
    assert result[os.path.normpath(str(protected_path))] is None
    assert result[os.path.normpath(str(locked_path))] is None
    assert result[os.path.normpath(str(records[0][0]))] == "fingerprint:worktree-00"


def test_parallel_worktree_fingerprints_match_serial_results_for_50_trees(
    tmp_path: Path,
) -> None:
    main = tmp_path / "main"
    records: list[tuple[Path, str | None]] = []
    details: dict[str, dict[str, str]] = {}
    extras: dict[str, dict[str, object]] = {}
    for index in range(50):
        path = tmp_path / f"tree-{index:02d}"
        nested = path / "nested"
        nested.mkdir(parents=True)
        (path / "tracked.txt").write_text(f"tree {index}", encoding="utf-8")
        (nested / "ignored.cache").write_text(f"cache {index}", encoding="utf-8")
        key = os.path.normpath(str(path))
        records.append((path, None))
        details[key] = {"HEAD": f"{index:040x}", "branch": f"branch-{index}"}
        extras[key] = {
            "recent": index % 2 == 0,
            "recent_error": None,
            "busy_branch": index % 3 == 0,
        }
    records.extend(((main, None), (tmp_path / "locked", "owner lock")))
    protected = msa_delete.ProtectionSnapshot(
        paths=[msa_delete.ProtectedPath(tmp_path / "protected", "protected fixture")]
    )
    records.append((tmp_path / "protected", None))

    def serial_fingerprint(record: tuple[Path, str | None]) -> tuple[str, str | None]:
        path, lock_reason = record
        key = os.path.normpath(str(path))
        if path == main or lock_reason is not None or path.name == "protected":
            return key, None
        extra = extras[key]
        return key, msa_reclaim_plan._worktree_state_fingerprint(  # pyright: ignore[reportPrivateUsage]
            path,
            details[key]["HEAD"],
            details[key]["branch"],
            lock_reason,
            recent=extra["recent"] is True,
            recent_error=None,
            busy_branch=extra["busy_branch"] is True,
        )

    expected = dict(serial_fingerprint(record) for record in records)
    actual = msa_reclaim_plan._worktree_state_fingerprints(  # pyright: ignore[reportPrivateUsage]
        records,
        main_checkout=main,
        record_details=details,
        extras_by_path=extras,
        protected=protected,
        reuse_context_available=True,
        worker_count=7,
    )

    assert actual == expected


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
        now_epoch=FIXED_NOW_2026,
    )
    assert code == 0
    assert plan["worktree_total"] == 1
    for args in calls:
        assert "--execute" not in args
        assert "prepare" not in args


def _scratch_fixture(tmp_path: Path) -> tuple[Path, Path, Path]:
    root = tmp_path / "project"
    scratch_root = root / ".task-data/_scratch"
    output_dir = scratch_root / "report"
    output_dir.mkdir(parents=True)
    (root / "tools").mkdir()
    (root / "tools/protected_paths.txt").write_text("", encoding="utf-8")
    return root, scratch_root, output_dir


def _scratch_runner(
    root: Path,
    *,
    opened: Path | None = None,
    fail_lsof_coverage: bool = False,
    merge_branch: str | None = None,
    merge_tip: str = "b" * 40,
    merge_epoch: int = 1_800_000_000,
) -> msa_reclaim_plan.Runner:
    def run(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        del cwd, timeout
        args = list(argv)
        if args[:2] == ["du", "-sk"]:
            return subprocess.CompletedProcess(args, 0, f"1\t{args[-1]}\n", "")
        if args and args[0] == "lsof":
            if fail_lsof_coverage:
                return subprocess.CompletedProcess(args, 0, "p99\nn/not-the-sentinel\n", "")
            sentinel = next(
                (root / ".task-data/_scratch").glob("*/.msa-reclaim-lsof-sentinel")
            ).resolve()
            open_line = f"n{opened.resolve()}\n" if opened is not None else ""
            return subprocess.CompletedProcess(args, 0, f"p99\nn{sentinel}\n{open_line}", "")
        if args[:2] == ["git", "for-each-ref"]:
            output = f"refs/remotes/origin/{merge_branch}\0{merge_tip}\n" if merge_branch else ""
            return subprocess.CompletedProcess(args, 0, output, "")
        if args[:3] == ["git", "log", "--first-parent"]:
            output = f"{'a' * 40} {merge_tip}\0{merge_epoch}\n" if merge_branch else ""
            return subprocess.CompletedProcess(args, 0, output, "")
        return subprocess.CompletedProcess(args, 2, "", f"unexpected command: {args}")

    return run


def _classify_fixture(
    root: Path,
    scratch_root: Path,
    output_dir: Path,
    *,
    runner: msa_reclaim_plan.Runner,
    now_epoch: float,
    recent_conversation_paths: set[str] | None = None,
    recent_conversation_error: str | None = None,
) -> tuple[list[msa_reclaim_plan.JsonObject], list[dict[str, str]]]:
    return msa_reclaim_plan.classify_scratch(
        scratch_root,
        output_dir=output_dir,
        root=root,
        runner=runner,
        holders_report={},
        now_epoch=now_epoch,
        recent_conversation_paths=recent_conversation_paths,
        recent_conversation_error=recent_conversation_error,
    )


@pytest.mark.parametrize(
    "now_epoch", [FIXED_NOW_2026, FIXED_NOW_2027], ids=["fixed-2026", "fixed-2027"]
)
def test_scratch_categories_are_exclusive_and_cover_every_top_level_directory(
    tmp_path: Path, now_epoch: float
) -> None:
    root, scratch_root, output_dir = _scratch_fixture(tmp_path)
    now = now_epoch
    cases = {
        "space-leases": "SCRATCH_INFRA",
        "legacy-clone": "SCRATCH_CLONE",
        "database-run": "SCRATCH_HAS_DATABASE",
        "recent-run": "SCRATCH_ACTIVE",
        "conversation-run": "SCRATCH_ACTIVE",
        "git-worktree-run": "SCRATCH_REFERENCED",
        "claimed-run": "SCRATCH_ACTIVE",
        "protected-run": "SCRATCH_REFERENCED",
        "open-run": "SCRATCH_OPEN",
        "old-run": "SCRATCH_DELETE_NOW",
    }
    for name in cases:
        (scratch_root / name).mkdir()
    (scratch_root / "legacy-clone/.msa-apfs-clone-old").mkdir()
    (scratch_root / "git-worktree-run/.git").write_text(
        "gitdir: /tmp/worktree.git\n", encoding="utf-8"
    )
    (scratch_root / "database-run/results.db").write_bytes(b"sqlite")
    recent_file = scratch_root / "recent-run/results.txt"
    recent_file.write_text("recent", encoding="utf-8")
    protected_file = root / "tools/protected_paths.txt"
    protected_file.write_text("/protected-run\n", encoding="utf-8")
    claimed = scratch_root / "claimed-run/old.txt"
    claimed.write_text("old", encoding="utf-8")
    owner_dir = scratch_root / "run-guard-20261220/task-claim"
    owner_dir.mkdir(parents=True)
    (owner_dir / "owner.json").write_text(
        json.dumps(
            {
                "code": "task-claim",
                "branch": "codex/unmerged",
                "created_at": datetime.fromtimestamp(now - 2 * 86400, UTC).isoformat(),
                "output_root_normalized": "claimed-run",
            }
        ),
        encoding="utf-8",
    )
    stale = now - 20 * 86400
    for name in (
        "claimed-run",
        "claimed-run/old.txt",
        "protected-run",
        "open-run",
        "old-run",
    ):
        target = scratch_root / name
        os.utime(target, (stale, stale))
    os.utime(recent_file, (now - 2 * 86400, now - 2 * 86400))
    os.utime(scratch_root / "recent-run", (now - 2 * 86400, now - 2 * 86400))
    open_file = scratch_root / "open-run/open.txt"
    open_file.write_text("open", encoding="utf-8")
    os.utime(open_file, (stale, stale))
    os.utime(scratch_root / "open-run", (stale, stale))

    items, failures = _classify_fixture(
        root,
        scratch_root,
        output_dir,
        runner=_scratch_runner(root, opened=open_file),
        now_epoch=now,
        recent_conversation_paths={str(scratch_root / "conversation-run")},
    )
    assert failures == []
    by_name = {Path(str(item["path"])).name: str(item["category"]) for item in items}
    assert {name: by_name[name] for name in cases} == cases
    counts = msa_reclaim_plan.count_categories(items, msa_reclaim_plan.SCRATCH_CATEGORIES)
    assert sum(counts.values()) == len(cases) + 2  # run-guard records and this report output
    assert len({item["category"] for item in items}) <= len(msa_reclaim_plan.SCRATCH_CATEGORIES)
    assert (
        next(item for item in items if item["path"] == str(scratch_root / "claimed-run"))[
            "task_code"
        ]
        == "task-claim"
    )
    plan: msa_reclaim_plan.JsonObject = {
        "items": items,
        "counts": {
            "STALE_PREVIEW_DELETE_NOW": 0,
            "BACKUP_DELETE_NOW": 0,
            "CLONE_DELETE_NOW": 0,
            "DELETE_NOW": 0,
            "SALVAGE_NOW": 0,
        },
        "project_root": str(root),
        "main_checkout": {"matches_remote_main": True},
        "sources": {
            "retention": {"status": "ok"},
            "holders": {"status": "ok"},
            "stale_previews": {"status": "ok", "private_bytes": 0},
            "scratch": {"status": "ok"},
            "worktrees": {"status": "ok"},
            "protection_snapshot": {"status": "ok"},
            "worktree_context": {"status": "ok"},
            "salvage": {"status": "ok"},
        },
        "failures": [],
        "scratch_only": True,
        "scratch_delete_count": counts["SCRATCH_DELETE_NOW"],
        "owner_list_status": {
            name: {"status": "available"}
            for name in msa_reclaim_plan.LIST_SOURCE_DEPENDENCIES
        },
    }
    msa_reclaim_plan.write_outputs(output_dir, plan)
    delete_list = (output_dir / "scratch-delete.txt").read_text(encoding="utf-8")
    assert str(scratch_root / "database-run") not in delete_list
    assert str(scratch_root / "old-run") in delete_list


def test_scratch_recent_conversation_scan_failure_disables_cleanable_classification(
    tmp_path: Path,
) -> None:
    root, scratch_root, output_dir = _scratch_fixture(tmp_path)
    candidate = scratch_root / "old-run"
    candidate.mkdir()
    old = FIXED_NOW_2026 - 20 * 86400
    os.utime(candidate, (old, old))

    items, failures = _classify_fixture(
        root,
        scratch_root,
        output_dir,
        runner=_scratch_runner(root),
        now_epoch=FIXED_NOW_2026,
        recent_conversation_error="session directory unreadable",
    )

    item = next(row for row in items if row.get("path") == str(candidate))
    assert item["category"] == "SCRATCH_UNKNOWN"
    assert failures == [
        {"source": "scratch_recent_conversations", "error": "session directory unreadable"}
    ]


@pytest.mark.parametrize("nested_state", ["dirty", "unpushed"])
def test_nested_worktree_protects_parent_scratch_from_delete(
    tmp_path: Path, nested_state: str
) -> None:
    root, scratch_root, output_dir = _scratch_fixture(tmp_path)
    parent = scratch_root / f"old-{nested_state}-parent"
    nested = parent / "runs" / f"{nested_state}-worktree"
    nested.mkdir(parents=True)
    git_marker = nested / ".git"
    git_marker.write_text("gitdir: /synthetic/.git/worktrees/test\n", encoding="utf-8")
    state_marker = nested / f"{nested_state}-evidence.txt"
    state_marker.write_text(nested_state, encoding="utf-8")
    old = FIXED_NOW_2026 - 20 * 86400
    for entry in (parent, parent / "runs", nested, git_marker, state_marker):
        os.utime(entry, (old, old))

    items, failures = _classify_fixture(
        root,
        scratch_root,
        output_dir,
        runner=_scratch_runner(root),
        now_epoch=FIXED_NOW_2026,
    )

    item = next(row for row in items if row.get("path") == str(parent))
    assert item["category"] == "SCRATCH_REFERENCED"
    assert "nested Git metadata/worktree" in str(item["reason"])
    assert failures == []


def test_nested_merge_pending_marker_protects_parent_scratch(tmp_path: Path) -> None:
    root, scratch_root, output_dir = _scratch_fixture(tmp_path)
    parent = scratch_root / "old-pending-parent"
    nested = parent / "deep" / "stage"
    nested.mkdir(parents=True)
    marker = nested / "MERGE_PENDING.json"
    marker.write_text("{}", encoding="utf-8")
    old = FIXED_NOW_2026 - 20 * 86400
    for entry in (parent, parent / "deep", nested, marker):
        os.utime(entry, (old, old))

    items, failures = _classify_fixture(
        root,
        scratch_root,
        output_dir,
        runner=_scratch_runner(root),
        now_epoch=FIXED_NOW_2026,
    )

    item = next(row for row in items if row.get("path") == str(parent))
    assert item["category"] == "SCRATCH_REFERENCED"
    assert "MERGE_PENDING.json" in str(item["reason"])
    assert failures == []


def test_scratch_symlink_fails_closed(tmp_path: Path) -> None:
    root, scratch_root, output_dir = _scratch_fixture(tmp_path)
    parent = scratch_root / "old-with-symlink"
    parent.mkdir()
    target = tmp_path / "outside.txt"
    target.write_text("outside", encoding="utf-8")
    try:
        (parent / "link.txt").symlink_to(target)
    except OSError as exc:
        pytest.skip(f"symlink creation is unavailable: {exc}")
    old = FIXED_NOW_2026 - 20 * 86400
    os.utime(parent, (old, old))

    items, failures = _classify_fixture(
        root,
        scratch_root,
        output_dir,
        runner=_scratch_runner(root),
        now_epoch=FIXED_NOW_2026,
    )

    item = next(row for row in items if row.get("path") == str(parent))
    assert item["category"] == "SCRATCH_UNKNOWN"
    assert "symlink prevents complete scratch inspection" in str(item["reason"])
    assert failures == []


def test_scratch_incomplete_nested_scan_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, scratch_root, output_dir = _scratch_fixture(tmp_path)
    parent = scratch_root / "old-unreadable-child"
    unreadable = parent / "private"
    unreadable.mkdir(parents=True)
    old = FIXED_NOW_2026 - 20 * 86400
    os.utime(unreadable, (old, old))
    os.utime(parent, (old, old))
    real_scandir = os.scandir

    def fail_nested(path: str | os.PathLike[str]) -> object:
        if Path(path).resolve() == unreadable.resolve():
            raise PermissionError("synthetic nested scan denied")
        return real_scandir(path)

    monkeypatch.setattr(msa_reclaim_plan.os, "scandir", fail_nested)
    items, failures = _classify_fixture(
        root,
        scratch_root,
        output_dir,
        runner=_scratch_runner(root),
        now_epoch=FIXED_NOW_2026,
    )

    item = next(row for row in items if row.get("path") == str(parent))
    assert item["category"] == "SCRATCH_UNKNOWN"
    assert "synthetic nested scan denied" in str(item["reason"])
    assert failures == []


def test_clone_with_merge_pending_marker_is_not_a_delete_candidate(tmp_path: Path) -> None:
    scratch_root = tmp_path / ".task-data/_scratch"
    clone_dir = scratch_root / "clone-run"
    clone_dir.mkdir(parents=True)
    clone = clone_dir / "clone.sqlite3"
    clone.write_bytes(b"sqlite")
    safe_clone_dir = scratch_root / "safe-clone-run"
    safe_clone_dir.mkdir()
    safe_clone = safe_clone_dir / "safe-clone.sqlite3"
    safe_clone.write_bytes(b"sqlite")
    (clone_dir / "MERGE_PENDING.json").write_text("{}", encoding="utf-8")
    report: msa_reclaim_plan.JsonObject = {
        "items": [
            {
                "delete_candidate": True,
                "delete_assets": [str(clone), str(safe_clone)],
                "status": "RELEASED",
                "holder": "TEST",
                "clone_size_bytes": clone.stat().st_size,
            }
        ]
    }

    items = msa_reclaim_plan._clone_delete_items(  # pyright: ignore[reportPrivateUsage]
        report,
        lambda _path: 1,
        scratch_root=scratch_root,
        audit_path=scratch_root / "merge_pending_audit/merged_verified.json",
        runtime=_runtime(tmp_path),
    )

    by_path = {str(item["path"]): item for item in items}
    assert by_path[str(clone)]["category"] == "CLONE_UNKNOWN"
    assert "MERGE_PENDING.json" in str(by_path[str(clone)]["reason"])
    assert by_path[str(safe_clone)]["category"] == "CLONE_DELETE_NOW"


def test_write_outputs_replaces_stale_clone_list_with_final_classifications(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    output_dir = root / ".task-data/_scratch/report"
    output_dir.mkdir(parents=True)
    clones_path = output_dir / "clones.txt"
    clones_path.write_text("/stale/previous/candidate.sqlite3\n", encoding="utf-8")
    final_path = root / ".task-data/_scratch/current/candidate.sqlite3"
    plan: msa_reclaim_plan.JsonObject = {
        "items": [
            {
                "path": str(final_path),
                "category": "CLONE_DELETE_NOW",
                "reason": "synthetic final classification",
            }
        ],
        "counts": {
            "STALE_PREVIEW_DELETE_NOW": 0,
            "BACKUP_DELETE_NOW": 0,
            "CLONE_DELETE_NOW": 1,
            "DELETE_NOW": 0,
            "SALVAGE_NOW": 0,
        },
        "project_root": str(root),
        "main_checkout": {"matches_remote_main": True},
        "sources": {
            "retention": {"status": "ok"},
            "holders": {"status": "ok"},
            "stale_previews": {"status": "ok", "private_bytes": 0},
            "scratch": {"status": "ok"},
            "worktrees": {"status": "ok"},
            "protection_snapshot": {"status": "ok"},
            "worktree_context": {"status": "ok"},
            "salvage": {"status": "ok"},
        },
        "failures": [],
        "owner_list_status": {
            name: {"status": "available"}
            for name in msa_reclaim_plan.LIST_SOURCE_DEPENDENCIES
        },
        "scratch_delete_count": 0,
        "scratch_only": False,
    }

    msa_reclaim_plan.write_outputs(output_dir, plan)

    assert clones_path.read_text(encoding="utf-8") == f"{final_path}\n"


@pytest.mark.parametrize(
    ("conflicting_unknown", "clone_count", "expected_reason"),
    [
        (False, 2, "final clone classification count does not match actionable paths"),
        (True, 1, "conflicting final clone classifications share a path"),
    ],
)
def test_write_outputs_clears_stale_clone_list_when_final_gate_is_invalid(
    tmp_path: Path,
    conflicting_unknown: bool,
    clone_count: int,
    expected_reason: str,
) -> None:
    root = tmp_path / "project"
    output_dir = root / ".task-data/_scratch/report"
    output_dir.mkdir(parents=True)
    clones_path = output_dir / "clones.txt"
    clones_path.write_text("/stale/previous/candidate.sqlite3\n", encoding="utf-8")
    path = str(root / ".task-data/_scratch/current/candidate.sqlite3")
    items: list[msa_reclaim_plan.JsonObject] = [
        {"path": path, "category": "CLONE_DELETE_NOW", "reason": "candidate"}
    ]
    if conflicting_unknown:
        items.append({"path": path, "category": "CLONE_UNKNOWN", "reason": "uncertain"})
    plan: msa_reclaim_plan.JsonObject = {
        "items": items,
        "counts": {
            "STALE_PREVIEW_DELETE_NOW": 0,
            "BACKUP_DELETE_NOW": 0,
            "CLONE_DELETE_NOW": clone_count,
            "DELETE_NOW": 0,
            "SALVAGE_NOW": 0,
        },
        "project_root": str(root),
        "main_checkout": {"matches_remote_main": True},
        "sources": {
            "retention": {"status": "ok"},
            "holders": {"status": "ok"},
            "stale_previews": {"status": "ok", "private_bytes": 0},
            "scratch": {"status": "ok"},
            "worktrees": {"status": "ok"},
            "protection_snapshot": {"status": "ok"},
            "worktree_context": {"status": "ok"},
            "salvage": {"status": "ok"},
        },
        "failures": [],
        "owner_list_status": {
            name: {"status": "available"}
            for name in msa_reclaim_plan.LIST_SOURCE_DEPENDENCIES
        },
        "scratch_delete_count": 0,
        "scratch_only": False,
    }

    msa_reclaim_plan.write_outputs(output_dir, plan)

    assert clones_path.read_text(encoding="utf-8") == ""
    counts = cast(dict[str, int | None], plan["counts"])
    owner_status = cast(msa_reclaim_plan.JsonObject, plan["owner_list_status"])
    clone_status = cast(msa_reclaim_plan.JsonObject, owner_status["clones"])
    assert counts["CLONE_DELETE_NOW"] is None
    assert clone_status["status"] == "disabled"
    assert clone_status["reason"] == expected_reason


def test_scratch_inspections_use_bounded_parallel_workers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root, scratch_root, output_dir = _scratch_fixture(tmp_path)
    for index in range(24):
        (scratch_root / f"folder-{index:02d}").mkdir()

    active = 0
    maximum = 0
    lock = threading.Lock()

    def inspect(_path: Path) -> tuple[float, bool, str | None, bool, bool]:
        nonlocal active, maximum
        with lock:
            active += 1
            maximum = max(maximum, active)
        try:
            time.sleep(0.01)
            return FIXED_NOW_2026 - 20 * 86400, False, None, False, False
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(msa_reclaim_plan, "_scratch_metadata", inspect)
    items, failures = _classify_fixture(
        root,
        scratch_root,
        output_dir,
        runner=_scratch_runner(root),
        now_epoch=FIXED_NOW_2026,
    )

    assert failures == []
    assert len(items) == 25
    assert 1 < maximum <= msa_reclaim_plan.SCRATCH_INSPECTION_WORKERS


def test_recent_next_round_prompt_and_protected_paths_references_are_retained(
    tmp_path: Path,
) -> None:
    root, scratch_root, output_dir = _scratch_fixture(tmp_path)
    now = FIXED_NOW_2026
    protected = scratch_root / "protected-name"
    prompted = scratch_root / "prompt-name"
    protected.mkdir()
    prompted.mkdir()
    (root / "tools/protected_paths.txt").write_text("/protected-name\n", encoding="utf-8")
    next_round = scratch_root / "next-round-20261221"
    next_round.mkdir()
    prompt = next_round / "README.md"
    prompt.write_text("prompt-name remains referenced", encoding="utf-8")
    os.utime(prompt, (now, now))
    stale = now - 30 * 86400
    for path in (protected, prompted):
        os.utime(path, (stale, stale))
    items, failures = _classify_fixture(
        root,
        scratch_root,
        output_dir,
        runner=_scratch_runner(root),
        now_epoch=now,
    )
    assert failures == []
    by_path = {item["path"]: item for item in items}
    assert by_path[str(protected)]["category"] == "SCRATCH_REFERENCED"
    assert by_path[str(prompted)]["category"] == "SCRATCH_REFERENCED"
    assert "README.md" in str(by_path[str(prompted)]["reason"])


def test_recent_unfinished_claim_becomes_delete_candidate_after_exact_second_parent_merge(
    tmp_path: Path,
) -> None:
    root, scratch_root, output_dir = _scratch_fixture(tmp_path)
    now = FIXED_NOW_2026
    old = scratch_root / "merged-old-output"
    old.mkdir()
    old_file = old / "result.txt"
    old_file.write_text("old", encoding="utf-8")
    stale = now - 30 * 86400
    os.utime(old_file, (stale, stale))
    os.utime(old, (stale, stale))
    owner_dir = scratch_root / "run-guard-20261220/task-merged"
    owner_dir.mkdir(parents=True)
    created = now - 2 * 86400
    (owner_dir / "owner.json").write_text(
        json.dumps(
            {
                "code": "task-merged",
                "branch": "codex/merged",
                "created_at": datetime.fromtimestamp(created, UTC).isoformat(),
                "output_root_normalized": "merged-old-output",
            }
        ),
        encoding="utf-8",
    )
    items, failures = _classify_fixture(
        root,
        scratch_root,
        output_dir,
        runner=_scratch_runner(
            root,
            merge_branch="codex/merged",
            merge_epoch=int(now - 86400),
        ),
        now_epoch=now,
    )
    assert failures == []
    item = next(value for value in items if value["path"] == str(old))
    assert item["category"] == "SCRATCH_DELETE_NOW"


def test_lsof_coverage_failure_moves_every_scratch_directory_to_unknown(tmp_path: Path) -> None:
    root, scratch_root, output_dir = _scratch_fixture(tmp_path)
    (scratch_root / "old-a").mkdir()
    (scratch_root / "old-b").mkdir()
    items, failures = _classify_fixture(
        root,
        scratch_root,
        output_dir,
        runner=_scratch_runner(root, fail_lsof_coverage=True),
        now_epoch=FIXED_NOW_2026,
    )
    assert len(items) == 3  # two candidates and this task's output directory
    assert {item["category"] for item in items} == {"SCRATCH_UNKNOWN"}
    assert failures and failures[0]["source"] == "scratch_lsof"


def test_du_timeout_sets_null_size_and_unknown_category(tmp_path: Path) -> None:
    root, scratch_root, output_dir = _scratch_fixture(tmp_path)
    slow = scratch_root / "slow-folder"
    slow.mkdir()
    base = _scratch_runner(root)

    def slow_du(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        if argv[:2] == ["du", "-sk"] and argv[-1] == str(slow):
            raise subprocess.TimeoutExpired(argv, timeout)
        return base(argv, cwd=cwd, timeout=timeout)

    items, failures = _classify_fixture(
        root,
        scratch_root,
        output_dir,
        runner=slow_du,
        now_epoch=FIXED_NOW_2026,
    )
    item = next(value for value in items if value["path"] == str(slow))
    assert item["category"] == "SCRATCH_UNKNOWN"
    assert item["logical_bytes"] is None
    assert "du failed" in str(item["reason"])
    assert failures == []


def test_scratch_only_skips_worktree_evaluation_and_backups(tmp_path: Path) -> None:
    root = tmp_path / "project"
    scratch_root = root / ".task-data/_scratch"
    output_dir = scratch_root / "run-output"
    output_dir.mkdir(parents=True)
    _runtime(root)
    calls: list[list[str]] = []
    plan, code = msa_reclaim_plan.build_plan(
        output_dir,
        runtime=_runtime(root),
        scratch_only=True,
        runner=_fake_runner(root, calls),
        now_epoch=FIXED_NOW_2026,
    )
    assert code == 0
    assert plan["observed_at"] == datetime.fromtimestamp(FIXED_NOW_2026, UTC).isoformat(
        timespec="seconds"
    )
    assert plan["worktree_total"] is None
    assert not any("worktree" in " ".join(args) for args in calls)
    assert not any("msa_backup_retention.py" in " ".join(args) for args in calls)


def test_majority_protection_source_failure_is_unknown_and_pauses_delete_commands(
    tmp_path: Path,
) -> None:
    root = tmp_path / "project"
    output_dir = root / ".task-data/_scratch/run-output"
    output_dir.mkdir(parents=True)
    calls: list[list[str]] = []
    base_runner = _fake_runner(root, calls)

    def many_worktrees(
        argv: list[str], *, cwd: Path, timeout: int
    ) -> subprocess.CompletedProcess[str]:
        if argv[:4] == ["git", "-C", str(root), "worktree"]:
            records = [f"worktree {root}\0HEAD {'a' * 40}\0branch refs/heads/main\0"]
            records.extend(
                f"worktree {root / f'wt-{index}'}\0HEAD {'b' * 40}\0"
                f"branch refs/heads/test-{index}\0"
                for index in range(1, 6)
            )
            return subprocess.CompletedProcess(argv, 0, "".join(records) + "\0", "")
        return base_runner(argv, cwd=cwd, timeout=timeout)

    plan, code = msa_reclaim_plan.build_plan(
        output_dir,
        runtime=_runtime(root),
        runner=many_worktrees,
        protection_snapshot=msa_delete.ProtectionSnapshot(errors=["product path scan timeout"]),
        salvage_preview=lambda _runtime: {"candidates": [], "kept": {}},
        now_epoch=FIXED_NOW_2026,
    )
    assert code == 2
    plan_failures = cast(list[msa_reclaim_plan.JsonObject], cast(list[object], plan["failures"]))
    assert any(failure.get("source") == "worktree_protection" for failure in plan_failures)
    assert cast(dict[str, object], plan["counts"])["DELETE_NOW"] is None
    msa_reclaim_plan.write_outputs(output_dir, plan)
    commands = (output_dir / "owner_commands.md").read_text(encoding="utf-8")
    assert "worktree 刪除清單停用" in commands
    assert "salvage 清單停用" in commands
    assert "--execute" not in commands
    assert "scratch-delete.txt" not in commands


def test_scratch_owner_step_uses_absolute_list_path_and_has_no_force(tmp_path: Path) -> None:
    project = tmp_path / "project"
    output_dir = project / ".task-data/_scratch/report"
    commands = msa_reclaim_plan.owner_commands(
        root=project,
        output_dir=output_dir,
        main={"matches_remote_main": True},
        source_statuses={
            "retention": {"status": "ok"},
            "holders": {"status": "ok"},
            "stale_previews": {"status": "ok"},
            "scratch": {"status": "ok"},
            "worktrees": {"status": "ok"},
            "protection_snapshot": {"status": "ok"},
            "worktree_context": {"status": "ok"},
            "salvage": {"status": "ok"},
        },
        source_failures=[],
        backup_count=0,
        clone_count=0,
        delete_count=0,
        salvage_count=0,
        scratch_count=5,
        stale_preview_count=0,
    )
    assert str(output_dir / "scratch-delete.txt") in commands
    assert str(project / "tools/msa_delete.py") in commands
    assert "--execute" in commands
    assert "--force" not in commands


def test_partial_holder_scan_never_publishes_candidates(tmp_path: Path) -> None:
    root, _, output = _scratch_fixture(tmp_path)
    original = _fake_runner(root, [])

    def interrupted(argv: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        if "--delete-list" in argv:
            destination = Path(argv[argv.index("--delete-list") + 1])
            destination.write_text("/unchecked/holder\n", encoding="utf-8")
            raise KeyboardInterrupt
        return original(argv, **kwargs)

    with pytest.raises(KeyboardInterrupt):
        msa_reclaim_plan.build_plan(
            output, runtime=_runtime(root), runner=interrupted, scratch_only=True
        )
    assert not (output / "clones.txt").exists()


def test_overlapping_references_and_legacy_clone_are_all_retained(tmp_path: Path) -> None:
    root, scratch, output = _scratch_fixture(tmp_path)
    for name in ("sample", "sample-extended", "old-container"):
        (scratch / name).mkdir()
    (scratch / "old-container" / ".msa-legacy-clone").mkdir()
    for folder in (scratch / "sample", scratch / "sample-extended"):
        os.utime(folder, (FIXED_NOW_2026 - 900000, FIXED_NOW_2026 - 900000))
    reference = root / "tools" / "references.py"
    reference.write_text("SAMPLE-extended", encoding="utf-8")
    os.utime(reference, (FIXED_NOW_2026, FIXED_NOW_2026))
    items, failures = _classify_fixture(
        root, scratch, output, runner=_scratch_runner(root), now_epoch=FIXED_NOW_2026
    )
    assert not failures
    categories = {Path(str(item["path"])).name: item["category"] for item in items}
    assert categories["sample"] == categories["sample-extended"] == "SCRATCH_REFERENCED"
    assert categories["old-container"] == "SCRATCH_CLONE"


@pytest.mark.parametrize("truncated", [False, True])
def test_group_sizes_require_all_paths_and_isolate_hardlinks(
    tmp_path: Path, truncated: bool
) -> None:
    root, scratch, output = _scratch_fixture(tmp_path)
    for index in range(40):
        (scratch / f"group {index}").mkdir()
    linked = scratch / "group 0" / "entry"
    linked.write_text("x", encoding="utf-8")
    os.link(linked, scratch / "group 1" / "alias")
    calls: list[list[str]] = []
    base = _scratch_runner(root)

    def run(argv: list[str], *, cwd: Path, timeout: int) -> subprocess.CompletedProcess[str]:
        if argv[:2] != ["du", "-sk"]:
            return base(argv, cwd=cwd, timeout=timeout)
        paths = argv[2:]
        calls.append(paths)
        reported = paths[1:] if truncated and len(paths) > 1 else paths
        return subprocess.CompletedProcess(argv, 0, "".join(f"1\t{p}\n" for p in reported), "")

    items, failures = _classify_fixture(
        root, scratch, output, runner=run, now_epoch=FIXED_NOW_2026
    )
    assert failures == []
    assert [str(scratch / "group 0")] in calls
    assert [str(scratch / "group 1")] in calls
    assert len(calls) == 4
    assert sum(len(batch) for batch in calls) == len(items) == 41
    for item in items:
        if truncated and item["path"] not in {str(scratch / f"group {i}") for i in (0, 1)}:
            assert item["category"] == "SCRATCH_UNKNOWN"
            assert item["logical_bytes"] is None
        else:
            assert item["logical_bytes"] == 1024
