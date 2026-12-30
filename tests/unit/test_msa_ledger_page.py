from __future__ import annotations

import fcntl
import json
import os
import subprocess
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from tools import msa_ledger_page as ledger


def _origin_main(_root: Path) -> str:
    return "a" * 40


def _zero_main_lag(_root: Path, _commit: object) -> int:
    return 0


def _one_main_lag(_root: Path, _commit: object) -> int:
    return 1


def test_integrated_review_rechecks_inventory_before_suggesting_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 23, 10, 0, tzinfo=UTC)
    scratch = tmp_path / ".task-data" / "_scratch"
    directory = scratch / "inventory"
    directory.mkdir(parents=True)
    output = str(scratch / "test-output")
    Path(output).mkdir()
    os.utime(Path(output), (now.timestamp() - 60, now.timestamp() - 60))
    output_stat = Path(output).lstat()
    claim = scratch / "run-guard-20261223" / "example"
    claim.mkdir(parents=True)
    (claim / "owner.json").write_text(
        json.dumps(
            {
                "code": "example",
                "created_at": now.isoformat(),
                "output_root_path": output,
            }
        )
    )
    (claim / "DONE").write_text(
        json.dumps(
            {
                "code": "example",
                "finished_at": now.isoformat(),
                "outcome": "COMPLETED",
                "result": output,
                "review_paths": ["tools/old.py"],
                "next_by": "agent",
            }
        )
    )
    plan: dict[str, object] = {
        "format_version": 2,
        "status": "COMPLETE",
        "exit_code": 0,
        "failures": [],
        "scratch_only": False,
        "origin_main": "a" * 40,
        "project_root": str(tmp_path),
        "observed_at": now.isoformat(),
        "owner_list_status": {
            name: {"status": "available", "reason": None} for name in ledger.LIST_CATEGORIES
        },
        "items": [
            {
                "path": output,
                "category": "SCRATCH_DELETE_NOW",
                "logical_bytes": 10,
                "path_kind": "directory",
                "path_mtime_ns": output_stat.st_mtime_ns,
            }
        ],
    }
    (directory / "plan.json").write_text(json.dumps(plan))
    revision = "a" * 40

    def current_main(_root: Path) -> str:
        return revision

    monkeypatch.setattr(ledger, "_current_main", current_main)
    monkeypatch.setattr(ledger, "_main_lag", _zero_main_lag)
    ledger_dir = scratch / "ledger"

    def refresh(at: datetime) -> dict[str, object]:
        return ledger.summarize_reclaim_plan(plan, observed_at=at, plan_path=directory)

    def run(at: datetime) -> tuple[bool, set[str], list[str]]:
        changed, alerts, _ = ledger.update_page(
            repo_root=tmp_path,
            scratch_root=scratch,
            ledger_dir=ledger_dir,
            now=at,
            auto=at == now,
            cleanup_refresh=refresh,
            pr_fetcher=lambda _: ([], None),
            free_bytes_reader=lambda _: 20 * ledger.GIB,
            boot_time_reader=lambda: now - timedelta(minutes=10),
        )
        state = json.loads((ledger_dir / "state.json").read_text())
        assert state["digest"]["tasks"][0]["formal_data"] == "UNKNOWN"
        return changed, {row["status"] for row in state["digest"]["resources"]}, alerts

    changed, statuses, _alerts = run(now)
    assert changed and statuses == {"PREVIEW_ONLY", "CODE_REVIEW"}
    changed, _statuses, alerts = run(now + timedelta(minutes=1))
    assert not changed and alerts == []
    revision = "b" * 40
    monkeypatch.setattr(ledger, "_main_lag", _one_main_lag)
    _changed, statuses, _alerts = run(now + timedelta(hours=1))
    assert statuses == {"PREVIEW_ONLY", "CODE_REVIEW"}
    assert "落後 1 個提交" in (ledger_dir / "README.md").read_text()
    assert "owner_commands.md" in (ledger_dir / "README.md").read_text()
    (directory / "plan.json").write_text(json.dumps({**plan, "status": "PARTIAL"}))
    _changed, statuses, alerts = run(now + timedelta(hours=2))
    assert "PREVIEW_ONLY" not in statuses
    assert "盤點格式不符" in alerts
    assert run(now + timedelta(hours=3))[2] == []
    (directory / "plan.json").write_text(json.dumps(plan))
    assert run(now + timedelta(hours=37))[1] == {"HOLD", "CODE_REVIEW"}


def test_no_reclaim_plan_lookup_through_external_link(tmp_path: Path) -> None:
    scratch = tmp_path / "_scratch"
    scratch.mkdir()
    redirect = scratch / "redirect"
    redirect.symlink_to(tmp_path, target_is_directory=True)
    (tmp_path / "plan.json").write_text(json.dumps({"items": [{"path": "wrong"}]}))
    rows, issue = ledger.load_plan_items(
        {"plan_path": str(redirect)},
        tmp_path,
        scratch,
        datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
    )
    assert rows == [] and issue


def _inventory_item(path: Path, category: str, *, head: str | None = None) -> dict[str, object]:
    metadata = path.lstat()
    kind = "directory" if path.is_dir() else "file" if path.is_file() else "other"
    if path.is_symlink():
        kind = "symlink"
    row: dict[str, object] = {
        "path": str(path),
        "category": category,
        "reason": "fixture candidate",
        "logical_bytes": 10,
        "path_kind": kind,
        "path_mtime_ns": metadata.st_mtime_ns,
    }
    if head is not None:
        row["head"] = head
    return row


def _write_inventory(
    root: Path,
    now: datetime,
    items: list[dict[str, object]],
    *,
    status: str = "COMPLETE",
    failures: list[dict[str, object]] | None = None,
    list_statuses: dict[str, dict[str, object]] | None = None,
) -> tuple[Path, Path, dict[str, object], dict[str, object]]:
    scratch = root / ".task-data" / "_scratch"
    directory = scratch / "inventory"
    directory.mkdir(parents=True, exist_ok=True)
    owner_status = list_statuses or {
        name: {"status": "available", "reason": None} for name in ledger.LIST_CATEGORIES
    }
    code = 0 if status == "COMPLETE" else 2
    plan: dict[str, object] = {
        "format_version": 2,
        "status": status,
        "exit_code": code,
        "failures": failures or [],
        "scratch_only": False,
        "origin_main": "a" * 40,
        "project_root": str(root),
        "observed_at": now.isoformat(),
        "owner_list_status": owner_status,
        "items": items,
    }
    (directory / "plan.json").write_text(json.dumps(plan), encoding="utf-8")
    cleanup = ledger.summarize_reclaim_plan(plan, observed_at=now, plan_path=directory)
    return scratch, directory, plan, cleanup


def test_partial_plan_keeps_independent_owner_lists_and_page_counts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    safe_path = root / ".task-data/_scratch/safe"
    safe_path.mkdir(parents=True)
    os.utime(safe_path, (now.timestamp() - 60, now.timestamp() - 60))
    unknown_backup = root / "backups" / "unknown.db"
    unknown_backup.parent.mkdir()
    unknown_backup.write_bytes(b"backup")
    os.utime(unknown_backup, (now.timestamp() - 60, now.timestamp() - 60))
    unknown_clone = root / ".task-data/_scratch/unknown-clone"
    unknown_clone.mkdir()
    os.utime(unknown_clone, (now.timestamp() - 60, now.timestamp() - 60))
    statuses: dict[str, dict[str, object]] = {
        name: {"status": "available", "reason": None} for name in ledger.LIST_CATEGORIES
    }
    statuses["backups"] = {"status": "disabled", "reason": "retention source failed"}
    items = [
        _inventory_item(safe_path, "SCRATCH_DELETE_NOW"),
        _inventory_item(unknown_backup, "BACKUP_DELETE_NOW"),
        _inventory_item(unknown_clone, "CLONE_UNKNOWN"),
    ]
    scratch, directory, _plan, cleanup = _write_inventory(
        root,
        now,
        items,
        status="PARTIAL",
        failures=[{"source": "retention", "error": "retention source failed"}],
        list_statuses=statuses,
    )
    monkeypatch.setattr(ledger, "_current_main", _origin_main)

    rows, issue, list_status, omitted, lag = ledger._load_plan_inventory(  # pyright: ignore[reportPrivateUsage]
        cleanup, root, scratch, now
    )
    visible = ledger._visible_cleanup_summary(  # pyright: ignore[reportPrivateUsage]
        cleanup, rows, statuses=list_status, omitted=omitted, main_lag=lag
    )
    page = ledger.render_page(
        now=now,
        free_bytes=10 * ledger.GIB,
        records=[],
        task_count=0,
        legacy_no_done_count=0,
        scan_issues=[],
        prs=[],
        pr_snapshot_at=now.isoformat(),
        pr_stale=False,
        cleanup=visible,
        repo_root=root,
        ledger_dir=scratch / "ledger",
        plan_issue=issue,
    )

    assert issue == ""
    assert [row["path"] for row in rows] == [str(safe_path)]
    assert omitted == {}
    assert list_status["scratch"]["item_count"] == 1
    assert list_status["backups"]["status"] == "disabled"
    assert "暫存資料夾清單可列 1 項" in page
    assert "備份清單停用：retention source failed" in page  # noqa: RUF001
    assert str(unknown_backup) not in page
    assert str(unknown_clone) not in page
    assert list_status["clones"]["item_count"] == 0
    assert (directory / "plan.json").is_file()


def test_expired_and_wrong_project_plans_list_no_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    candidate = root / ".task-data/_scratch/candidate"
    candidate.mkdir(parents=True)
    os.utime(candidate, (now.timestamp() - 60, now.timestamp() - 60))
    scratch, directory, plan, cleanup = _write_inventory(
        root, now, [_inventory_item(candidate, "SCRATCH_DELETE_NOW")]
    )
    monkeypatch.setattr(ledger, "_current_main", _origin_main)

    rows, expired_issue = ledger.load_plan_items(cleanup, root, scratch, now + timedelta(hours=37))
    assert rows == []
    assert "過期" in expired_issue

    changed = {**plan, "project_root": str(tmp_path / "other-project")}
    (directory / "plan.json").write_text(json.dumps(changed), encoding="utf-8")
    rows, project_issue = ledger.load_plan_items(cleanup, root, scratch, now)
    assert rows == []
    assert project_issue == "盤點專案不符"


def test_duplicate_candidate_paths_are_counted_but_not_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    candidate = root / ".task-data/_scratch/candidate"
    candidate.mkdir(parents=True)
    os.utime(candidate, (now.timestamp() - 60, now.timestamp() - 60))
    item = _inventory_item(candidate, "SCRATCH_DELETE_NOW")
    scratch, _directory, _plan, cleanup = _write_inventory(root, now, [item, item.copy()])
    monkeypatch.setattr(ledger, "_current_main", _origin_main)

    rows, issue, statuses, omitted, _lag = ledger._load_plan_inventory(  # pyright: ignore[reportPrivateUsage]
        cleanup, root, scratch, now
    )

    assert issue == ""
    assert rows == []
    assert statuses["scratch"]["item_count"] == 0
    assert omitted == {"盤點路徑重複": 2}


def test_cleanable_list_uses_reclaim_plan_items_only(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    plan_path = tmp_path / ".task-data/_scratch/plan-candidate"
    large_path = tmp_path / ".task-data/_scratch/large-file-example"
    statuses = {
        name: {"status": "available", "reason": None, "item_count": 1}
        for name in ledger.LIST_CATEGORIES
    }
    cleanup: dict[str, object] = {
        "status": "PARTIAL",
        "observed_at": now.isoformat(),
        "plan_path": str(tmp_path / ".task-data/_scratch/inventory"),
        "owner_list_status": statuses,
        "groups": {
            "clear": {
                "count": 1,
                "items": [
                    {
                        "path": str(plan_path),
                        "category": "SCRATCH_DELETE_NOW",
                        "reason": "plan item",
                        "logical_bytes": 100,
                    }
                ],
            }
        },
    }

    page = ledger.render_page(
        now=now,
        free_bytes=20 * ledger.GIB,
        records=[
            {
                "code": "large-file-task",
                "large_file_items": [
                    {"path": str(large_path), "reason": "large file", "logical_bytes": 10}
                ],
            }
        ],
        task_count=1,
        legacy_no_done_count=0,
        scan_issues=[],
        prs=[],
        pr_snapshot_at=now.isoformat(),
        pr_stale=False,
        cleanup=cleanup,
        repo_root=tmp_path,
        ledger_dir=tmp_path / ".task-data/_scratch/ledger",
        resources=[],
        plan_issue="",
    )

    cleanable_section = page.split("**可清理清單**", 1)[1].split("**任務資源**", 1)[0]
    assert str(plan_path) in cleanable_section
    assert str(large_path) not in cleanable_section
    assert str(large_path) in page


def test_cleanable_list_reports_candidates_omitted_after_twenty_items(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    statuses = {
        name: {"status": "available", "reason": None, "item_count": 25}
        for name in ledger.LIST_CATEGORIES
    }
    items = [
        {
            "path": f"/scratch/candidate-{index:02d}",
            "reason": "fixture candidate",
            "logical_bytes": 10,
        }
        for index in range(25)
    ]
    cleanup: dict[str, object] = {
        "owner_list_status": statuses,
        "groups": {"clear": {"count": 25, "items": items}},
    }

    page = ledger.render_page(
        now=now,
        free_bytes=20 * ledger.GIB,
        records=[],
        task_count=0,
        legacy_no_done_count=0,
        scan_issues=[],
        prs=[],
        pr_snapshot_at=now.isoformat(),
        pr_stale=False,
        cleanup=cleanup,
        repo_root=tmp_path,
        ledger_dir=tmp_path / ".task-data/_scratch/ledger",
        resources=[],
        plan_issue="",
    )

    cleanable_section = page.split("**可清理清單**", 1)[1].split("**任務資源**", 1)[0]
    assert "candidate-00" in cleanable_section
    assert "candidate-19" in cleanable_section
    assert "candidate-20" not in cleanable_section
    assert "另有 5 筆" in cleanable_section


def test_untrusted_plan_hides_cached_cleanable_items_and_preview_commands(
    tmp_path: Path,
) -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    candidate = tmp_path / ".task-data/_scratch/plan-candidate"
    candidate.mkdir(parents=True)
    os.utime(candidate, (now.timestamp() - 60, now.timestamp() - 60))
    _scratch, _directory, _plan, cleanup = _write_inventory(
        tmp_path, now, [_inventory_item(candidate, "SCRATCH_DELETE_NOW")]
    )

    page = ledger.render_page(
        now=now,
        free_bytes=20 * ledger.GIB,
        records=[],
        task_count=0,
        legacy_no_done_count=0,
        scan_issues=[],
        prs=[],
        pr_snapshot_at=now.isoformat(),
        pr_stale=False,
        cleanup=cleanup,
        repo_root=tmp_path,
        ledger_dir=tmp_path / ".task-data/_scratch/ledger",
        resources=[],
        plan_issue="盤點已過期",
    )

    cleanable_section = page.split("**可清理清單**", 1)[1].split("**任務資源**", 1)[0]
    assert "盤點已過期，暫停列出候選與預覽指令。" in cleanable_section  # noqa: RUF001
    assert "查不到；不判定可清。" in cleanable_section  # noqa: RUF001
    assert str(candidate) not in cleanable_section
    assert "--execute" not in cleanable_section
    assert "可列 1 項" not in cleanable_section
    assert "0 筆。" not in cleanable_section


def test_modified_path_and_changed_worktree_head_are_not_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    changed_path = root / ".task-data/_scratch/changed"
    changed_path.mkdir(parents=True)
    os.utime(changed_path, (now.timestamp() - 60, now.timestamp() - 60))
    scratch, _directory, _plan, cleanup = _write_inventory(
        root, now, [_inventory_item(changed_path, "SCRATCH_DELETE_NOW")]
    )
    changed_path.joinpath("new.txt").write_text("after inventory", encoding="utf-8")
    os.utime(changed_path, (now.timestamp() + 60, now.timestamp() + 60))
    monkeypatch.setattr(ledger, "_current_main", _origin_main)

    rows, _issue, _statuses, omitted, _lag = ledger._load_plan_inventory(  # pyright: ignore[reportPrivateUsage]
        cleanup, root, scratch, now
    )
    assert rows == []
    assert omitted == {"修改時間晚於盤點": 1}

    changed_type = root / ".task-data/_scratch/changed-type"
    changed_type.mkdir()
    os.utime(changed_type, (now.timestamp() - 60, now.timestamp() - 60))
    scratch, _directory, _plan, cleanup = _write_inventory(
        root, now, [_inventory_item(changed_type, "SCRATCH_DELETE_NOW")]
    )
    changed_type.rmdir()
    changed_type.write_text("replaced directory", encoding="utf-8")
    os.utime(changed_type, (now.timestamp() - 30, now.timestamp() - 30))
    rows, _issue, _statuses, omitted, _lag = ledger._load_plan_inventory(  # pyright: ignore[reportPrivateUsage]
        cleanup, root, scratch, now
    )
    assert rows == []
    assert omitted == {"路徑類型已改變": 1}

    worktree = root / ".task-worktrees/changed-head"
    worktree.mkdir(parents=True)
    os.utime(worktree, (now.timestamp() - 60, now.timestamp() - 60))
    scratch, _directory, _plan, cleanup = _write_inventory(
        root,
        now,
        [_inventory_item(worktree, "DELETE_NOW", head="b" * 40)],
    )

    def wrong_heads(_root: Path) -> dict[str, str]:
        return {os.path.normpath(str(worktree)): "c" * 40}

    monkeypatch.setattr(ledger, "_worktree_heads", wrong_heads)
    rows, _issue, _statuses, omitted, _lag = ledger._load_plan_inventory(  # pyright: ignore[reportPrivateUsage]
        cleanup, root, scratch, now
    )
    assert rows == []
    assert omitted == {"工作樹 HEAD 已改變": 1}


def _task(
    code: str,
    *,
    created_at: str,
    continued_from: str | None = None,
    done: dict[str, object] | None = None,
    owner_fields: dict[str, object] | None = None,
) -> dict[str, object]:
    owner: dict[str, object] = {
        "code": code,
        "created_at": created_at,
        "continued_from": continued_from,
        "goal": f"goal {code}",
    }
    if owner_fields:
        owner.update(owner_fields)
    return {
        "code": code,
        "owner": owner,
        "done": done,
        "released": False,
        "root_day": created_at,
    }


def test_continuation_chain_keeps_latest_row_and_counts_legacy_records() -> None:
    records = [
        _task("old-root", created_at="2020-01-01T00:00:00+08:00"),
        _task(
            "child",
            created_at="2026-12-22T10:00:00+08:00",
            continued_from="root",
            done={"code": "child", "finished_at": "2026-12-22T10:05:00+08:00", "reason": "blocked"},
        ),
        _task("root", created_at="2026-12-21T10:00:00+08:00"),
    ]

    chains = ledger.build_chains(records)

    assert len(chains) == 2
    chain_sizes = [row["chain_size"] for row in chains]
    assert all(isinstance(size, int) for size in chain_sizes)
    assert sum(cast(int, size) for size in chain_sizes) == len(records)
    latest = next(row for row in chains if row["code"] == "child")
    assert latest["chain_size"] == 2
    assert latest["collapsed_rows"] == 1
    assert latest["next_step"] == "未填下一步"
    old = next(row for row in chains if row["code"] == "old-root")
    assert old["status"] == "進行中"
    assert old["last_activity"] == "2020-01-01T00:00:00+08:00"


def test_scan_uses_helper_owner_as_alias_without_counting_index_name(tmp_path: Path) -> None:
    guard = tmp_path / "run-guard-20261223"
    task = guard / "task-a"
    task.mkdir(parents=True)
    (task / "owner.json").write_text(
        json.dumps({"code": "task-a", "created_at": "2026-12-23T09:00:00+08:00"}),
        encoding="utf-8",
    )
    helper = guard / "continued-parent-branch-hash" / "claims" / "task-a"
    helper.mkdir(parents=True)
    (helper / "owner.json").write_text(
        json.dumps({"code": "task-a", "created_at": "2026-12-23T09:00:00+08:00"}),
        encoding="utf-8",
    )
    helper_owner = guard / "branch-index-hash"
    helper_owner.mkdir()
    (helper_owner / "owner.json").write_text(
        json.dumps(
            {
                "code": "task-b",
                "created_at": "2026-12-23T09:05:00+08:00",
                "goal": "helper indexed task",
            }
        ),
        encoding="utf-8",
    )
    old_task = tmp_path / "run-guard-20261220" / "legacy-a"
    old_task.mkdir(parents=True)
    (old_task / "owner.json").write_text(
        json.dumps({"code": "legacy-a", "created_at": "2026-12-20T09:00:00+08:00"}),
        encoding="utf-8",
    )

    chains, count, legacy_count, missing_owner_count, issues = ledger.scan_run_guard(tmp_path)

    assert count == 3
    assert legacy_count == 1
    assert missing_owner_count == 0
    assert len(chains) == 3
    assert not issues


def test_scan_run_guard_counts_legacy_missing_owner_without_hiding_new_errors(
    tmp_path: Path,
) -> None:
    old_task = tmp_path / "run-guard-20261211" / "old-no-owner"
    old_dashed_task = tmp_path / "run-guard-2026-12-12" / "old-dashed-no-owner"
    new_task = tmp_path / "run-guard-20261220" / "new-no-owner"
    new_dashed_task = tmp_path / "run-guard-2026-12-20" / "new-dashed-no-owner"
    old_task.mkdir(parents=True)
    old_dashed_task.mkdir(parents=True)
    new_task.mkdir(parents=True)
    new_dashed_task.mkdir(parents=True)

    chains, count, _legacy_done, legacy_owner_count, issues = ledger.scan_run_guard(tmp_path)

    assert count == 4
    assert len(chains) == 4
    assert legacy_owner_count == 2
    assert len(issues) == 2
    assert "new-no-owner: owner.json missing or unsafe file" in issues
    assert "new-dashed-no-owner: owner.json missing or unsafe file" in issues


def test_live_status_uses_injected_clock_and_boot_time() -> None:
    now = datetime(2026, 12, 24, 12, 2, tzinfo=UTC)
    boot = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    task: dict[str, object] = {"code": "live", "owner": {}, "done": None}

    assert (
        ledger.classify_task_status(
            task,
            now=now,
            boot_time=boot,
            last_write=boot - timedelta(minutes=1),
            activity_unknown=False,
            has_followup=False,
            merged_pr=False,
            pr_unknown=False,
        )
        == "已停"
    )
    assert (
        ledger.classify_task_status(
            task,
            now=now,
            boot_time=boot,
            last_write=boot + timedelta(minutes=1),
            activity_unknown=False,
            has_followup=False,
            merged_pr=False,
            pr_unknown=False,
        )
        == "進行中"
    )
    assert (
        ledger.classify_task_status(
            task,
            now=now,
            boot_time=boot,
            last_write=now - timedelta(minutes=61),
            activity_unknown=False,
            has_followup=False,
            merged_pr=False,
            pr_unknown=False,
        )
        == "已停"
    )
    assert (
        ledger.classify_task_status(
            task,
            now=now,
            boot_time=boot,
            last_write=None,
            activity_unknown=True,
            has_followup=False,
            merged_pr=False,
            pr_unknown=False,
        )
        == "查不到"
    )
    assert (
        ledger.classify_task_status(
            task,
            now=now,
            boot_time=boot,
            last_write=None,
            activity_unknown=False,
            has_followup=True,
            merged_pr=False,
            pr_unknown=False,
        )
        == "已由後續代號接手"
    )
    assert (
        ledger.classify_task_status(
            task,
            now=now,
            boot_time=boot,
            last_write=None,
            activity_unknown=False,
            has_followup=False,
            merged_pr=True,
            pr_unknown=False,
        )
        == "PR 已合併但沒結案"
    )


def test_task_activity_missing_folder_and_read_failure_are_unknown(tmp_path: Path) -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    scratch = tmp_path / "_scratch"
    missing = scratch / "run-guard-20261224" / "missing"
    task: dict[str, object] = {
        "code": "missing",
        "task_path": str(missing),
        "owner": {},
        "done": None,
    }

    last, unknown = ledger.read_task_activity(
        task,
        scratch_root=scratch,
        now=now,
        boot_time=now - timedelta(minutes=10),
        activity_reader=ledger.guard_output_activity,
        worktree_reader=ledger.guard_worktree_activity,
    )
    assert last is None and not unknown
    assert (
        ledger.classify_task_status(
            task,
            now=now,
            boot_time=now - timedelta(minutes=10),
            last_write=last,
            activity_unknown=unknown,
            has_followup=False,
            merged_pr=False,
            pr_unknown=False,
        )
        == "查不到"
    )

    def fail_read(_path: Path) -> tuple[float | None, bool]:
        raise OSError("synthetic read failure")

    last, unknown = ledger.read_task_activity(
        task,
        scratch_root=scratch,
        now=now,
        boot_time=now - timedelta(minutes=10),
        activity_reader=fail_read,
        worktree_reader=ledger.guard_worktree_activity,
    )
    assert last is None and unknown
    assert (
        ledger.classify_task_status(
            task,
            now=now,
            boot_time=now - timedelta(minutes=10),
            last_write=last,
            activity_unknown=unknown,
            has_followup=False,
            merged_pr=False,
            pr_unknown=False,
        )
        == "查不到"
    )


def test_interrupted_list_excludes_successors_merged_and_open_prs(tmp_path: Path) -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    scratch = tmp_path / "_scratch"
    codes = ("stopped", "followed", "merged", "open", "physical-done", "released")
    chains: list[dict[str, object]] = []
    for index, code in enumerate(codes):
        owner: dict[str, object] = {
            "code": code,
            "created_at": (now - timedelta(hours=2)).isoformat(),
            "goal": f"goal {code}",
        }
        if code in {"merged", "open"}:
            owner["pr"] = 123 if code == "merged" else 124
        done: dict[str, object] | None = None
        released = code == "released"
        if code == "physical-done":
            done = {
                "code": code,
                "finished_at": now.isoformat(),
                "outcome": "COMPLETED",
                "next_by": "owner",
                "next_step": "review final evidence",
            }
        task: dict[str, object] = {
            "code": code,
            "task_path": str(scratch / f"run-guard-{index}" / code),
            "owner": owner,
            "done": done,
            "released": released,
            "root_day": now.isoformat(),
        }
        chains.append({"code": code, "members": [task], "status": "進行中"})
    chains.append(
        {
            "code": "followed-child",
            "members": [
                {
                    "code": "followed-child",
                    "task_path": str(scratch / "child"),
                    "owner": {"code": "followed-child", "continued_from": "followed"},
                    "done": None,
                }
            ],
            "status": "進行中",
        }
    )
    clr_directory = scratch / "run-guard-5" / "clr2"
    clr_directory.mkdir(parents=True)
    (clr_directory / "progress.md").write_text(
        "PR #983 is merged; main checkout update is pending.\n", encoding="utf-8"
    )
    clr_task: dict[str, object] = {
        "code": "clr2",
        "task_path": str(clr_directory),
        "owner": {
            "code": "clr2",
            "created_at": (now - timedelta(hours=2)).isoformat(),
            "output_root_path": str(clr_directory),
        },
        "done": None,
        "root_day": now.isoformat(),
    }
    chains.append({"code": "clr2", "members": [clr_task], "status": "進行中"})
    old_write = (now - timedelta(minutes=61)).timestamp()
    result = ledger.apply_live_statuses(
        chains,
        now=now,
        boot_time=now - timedelta(minutes=5),
        scratch_root=scratch,
        prs=[
            {"number": 123, "state": "MERGED", "mergedAt": now.isoformat()},
            {"number": 124, "state": "OPEN", "mergedAt": None},
            {"number": 983, "state": "MERGED", "mergedAt": now.isoformat()},
        ],
        pr_stale=False,
        activity_reader=lambda _path: (old_write, False),
        worktree_reader=lambda _branch, _epoch: None,
    )
    by_code = {str(row["code"]): row for row in result}

    assert by_code["stopped"]["live_status"] == "已停"
    assert by_code["stopped"]["interrupted_unclaimed"] is True
    assert by_code["followed"]["live_status"] == "已由後續代號接手"
    assert by_code["followed"]["interrupted_unclaimed"] is False
    handoffs = cast(list[dict[str, object]], by_code["followed"]["handed_off"])
    assert handoffs == [{"from": "followed", "to": ["followed-child"]}]
    assert by_code["merged"]["live_status"] == "PR 已合併但沒結案"
    assert by_code["merged"]["interrupted_unclaimed"] is False
    assert by_code["open"]["live_status"] == "進行中"
    assert by_code["open"]["interrupted_unclaimed"] is False
    assert by_code["open"]["status"] == "進行中"
    open_member = cast(list[dict[str, object]], by_code["open"]["members"])[0]
    assert cast(dict[str, object], open_member["owner"])["pr"] == 124
    assert by_code["physical-done"]["live_status"] == "COMPLETED"
    assert by_code["physical-done"]["interrupted_unclaimed"] is False
    assert by_code["released"]["live_status"] == "已釋放"
    assert by_code["released"]["interrupted_unclaimed"] is False
    assert by_code["clr2"]["live_status"] == "PR 已合併但沒結案"
    assert by_code["clr2"]["merged_pr_number"] == 983
    assert by_code["clr2"]["interrupted_unclaimed"] is False
    page = ledger.render_page(
        now=now,
        free_bytes=20 * ledger.GIB,
        records=result,
        task_count=len(result),
        legacy_no_done_count=0,
        scan_issues=[],
        prs=[
            {"number": 123, "state": "MERGED", "mergedAt": now.isoformat()},
            {"number": 124, "state": "OPEN", "mergedAt": None},
            {"number": 983, "state": "MERGED", "mergedAt": now.isoformat()},
        ],
        pr_snapshot_at=now,
        pr_stale=False,
        cleanup=None,
        repo_root=tmp_path,
        ledger_dir=tmp_path / "ledger",
    )
    assert "## PR 已合併但沒結案" in page
    assert "`merged`" in page and "PR #123 已合併" in page
    assert "`clr2`" in page and "PR #983 已合併" in page
    assert "| open |" in page and "#124 OPEN" in page
    assert "`--continue-of open`" not in page


def test_blocked_diagnostics_show_responsible_party_and_missing_next_step(
    tmp_path: Path,
) -> None:
    records: list[dict[str, object]] = [
        {
            "code": "blocked-owner",
            "status": "BLOCKED",
            "next_by": "owner",
            "next_step": "核對正式授權來源",
        },
        {
            "code": "blocked-agent",
            "status": "BLOCKED",
            "next_by": "agent",
            "next_step": "重核精確 PR head",
        },
        {
            "code": "blocked-unassigned",
            "status": "BLOCKED",
            "next_by": "unassigned",
            "next_step": "未填下一步",
        },
        {
            "code": "blocked-unknown",
            "status": "BLOCKED",
            "next_by": None,
            "next_step": "查不到",
        },
    ]

    page = ledger.render_page(
        now=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
        free_bytes=20 * ledger.GIB,
        records=records,
        task_count=len(records),
        legacy_no_done_count=0,
        scan_issues=[],
        prs=[],
        pr_snapshot_at=None,
        pr_stale=False,
        cleanup=None,
        repo_root=tmp_path,
        ledger_dir=tmp_path / "ledger",
    )

    assert "**BLOCKED 負責人與下一步**" in page
    assert "`blocked-owner`：負責 `Owner`；下一步：核對正式授權來源。" in page  # noqa: RUF001
    assert "`blocked-agent`：負責 `Agent`；下一步：重核精確 PR head。" in page  # noqa: RUF001
    assert (
        "`blocked-unassigned`：負責 `未指派`；下一步：缺少可執行下一步（原值：未填下一步）。"  # noqa: RUF001
        in page
    )
    assert "`blocked-unknown`：負責 `UNKNOWN（未指定）`；下一步：UNKNOWN（來源查不清）。" in page  # noqa: RUF001


def test_recent_sections_fit_without_truncating_interrupted_tasks(tmp_path: Path) -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    handoffs = [{"from": f"handoff-{index}", "to": [f"successor-{index}"]} for index in range(78)]
    records: list[dict[str, object]] = [
        {"code": "handoff-root", "handed_off": handoffs, "live_status": "進行中"}
    ]
    records.extend(
        {
            "code": f"merged-{index}",
            "live_status": "PR 已合併但沒結案",
            "merged_pr_number": 1000 + index,
        }
        for index in range(44)
    )
    records.extend(
        {
            "code": f"interrupted-{index}",
            "live_status": "已停",
            "interrupted_unclaimed": True,
            "last_write": now.isoformat(),
            "progress_last_line": "test progress",
            "handoff_method": f"新代號加 --continue-of interrupted-{index}",
        }
        for index in range(24)
    )

    page = ledger.render_page(
        now=now,
        free_bytes=20 * ledger.GIB,
        records=records,
        task_count=len(records),
        legacy_no_done_count=0,
        scan_issues=[],
        prs=[],
        pr_snapshot_at=now,
        pr_stale=False,
        cleanup=None,
        repo_root=tmp_path,
        ledger_dir=tmp_path / "ledger",
    )

    assert len(page.splitlines()) <= ledger.PAGE_LIMIT
    assert "## 已由後續代號接手\uff08近三日\uff09" in page
    assert "另有 66 筆\uff0c完整清單見 state.json" in page
    assert "## PR 已合併但沒結案" in page
    assert "## 中斷未接手" in page
    assert "`interrupted-23`" in page


def test_live_status_snapshot_keeps_complete_recent_lists() -> None:
    handoffs = [{"from": f"handoff-{index}", "to": [f"successor-{index}"]} for index in range(78)]
    snapshot = ledger.live_status_snapshot(
        [
            {"code": "handoff-root", "handed_off": handoffs},
            {
                "code": "merged",
                "live_status": "PR 已合併但沒結案",
                "merged_pr_number": 983,
            },
            {
                "code": "interrupted",
                "live_status": "已停",
                "interrupted_unclaimed": True,
                "last_write": "2026-12-24T10:00:00+08:00",
                "progress_last_line": "synthetic progress",
                "handoff_method": "新代號加 --continue-of interrupted",
            },
        ]
    )

    assert len(cast(list[dict[str, object]], snapshot["handed_off"])) == 78
    assert cast(list[dict[str, object]], snapshot["merged_prs"]) == [{"code": "merged", "pr": 983}]
    assert cast(list[dict[str, object]], snapshot["interrupted_unclaimed"]) == [
        {
            "code": "interrupted",
            "last_write": "2026-12-24T10:00:00+08:00",
            "progress_last_line": "synthetic progress",
            "handoff_method": "新代號加 --continue-of interrupted",
        }
    ]


def test_light_output_root_keeps_the_formal_ledger_untouched(tmp_path: Path) -> None:
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    scratch = tmp_path / ".task-data" / "_scratch"
    output = scratch / "verification-output"
    formal = scratch / "ledger"

    ledger.update_page(
        repo_root=tmp_path,
        scratch_root=scratch,
        ledger_dir=formal,
        output_root=output,
        now=now,
        pr_fetcher=lambda _root: ([], None),
        free_bytes_reader=lambda _root: 20 * ledger.GIB,
        boot_time_reader=lambda: now - timedelta(minutes=10),
    )

    assert (output / "README.md").is_file()
    assert (output / "state.json").is_file()
    assert not formal.exists()


def test_low_space_page_lists_only_the_supplied_stale_previews(tmp_path: Path) -> None:
    preview = tmp_path / "data" / "databases" / ".import-preview.sqlite3"
    content = ledger.render_page(
        now=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
        free_bytes=6 * ledger.GIB,
        records=[],
        task_count=0,
        legacy_no_done_count=0,
        scan_issues=[],
        prs=[],
        pr_snapshot_at=None,
        pr_stale=False,
        cleanup=None,
        repo_root=tmp_path,
        ledger_dir=tmp_path / "output",
        stale_previews=[
            {"path": str(preview), "size": 2 * ledger.GIB, "reason": "creator pid is gone"}
        ],
    )

    assert "## 現在就能清的空間" in content
    assert str(preview) in content
    assert "--clean-stale-previews" in content
    assert "Owner 確認清理指令" in content


def test_low_space_preview_section_uses_current_space_not_display_snapshot(
    tmp_path: Path,
) -> None:
    unknown = ledger.render_page(
        now=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
        free_bytes=6 * ledger.GIB,
        current_free_bytes=4 * ledger.GIB,
        records=[],
        task_count=0,
        legacy_no_done_count=0,
        scan_issues=[],
        prs=[],
        pr_snapshot_at=None,
        pr_stale=False,
        cleanup=None,
        repo_root=tmp_path,
        ledger_dir=tmp_path / "output",
    )
    no_stales = ledger.render_page(
        now=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
        free_bytes=6 * ledger.GIB,
        current_free_bytes=4 * ledger.GIB,
        records=[],
        task_count=0,
        legacy_no_done_count=0,
        scan_issues=[],
        prs=[],
        pr_snapshot_at=None,
        pr_stale=False,
        cleanup=None,
        repo_root=tmp_path,
        ledger_dir=tmp_path / "output",
        stale_previews=[],
    )
    assert "## 現在就能清的空間" in unknown
    assert "匯入預覽\uff1a查不到" in unknown
    assert "## 現在就能清的空間" not in no_stales
    assert "已死的匯入預覽" not in no_stales


def test_stale_preview_scan_uses_the_merge_tool_verdict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tools import msa_merge

    database_dir = tmp_path / "data" / "databases"
    database_dir.mkdir(parents=True)
    preview = database_dir / (
        ".lottolab.atomic-preview-pid12345-start67890-0123456789abcdef0123456789abcdef.sqlite3"
    )
    preview.write_bytes(b"synthetic preview")

    def no_open_files() -> frozenset[str]:
        return frozenset()

    def creator_is_gone(_pid: int, _start: int) -> None:
        return None

    monkeypatch.setattr(msa_merge, "_open_file_names", no_open_files)
    monkeypatch.setattr(msa_merge, "_creator_blocker", creator_is_gone)
    inspected = msa_merge._inspect_previews(database_dir)  # pyright: ignore[reportPrivateUsage]
    stale = [item for item in inspected if item.stale]
    stdout = "\n".join(
        [f"STALE {item.path} ({item.size} bytes): {item.reason}" for item in stale]
        + [f"Stale preview files: {len(stale)}, {sum(item.size for item in stale)} bytes"]
    )

    def official_preview(command: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert command[-1] == "--clean-stale-previews"
        assert kwargs.get("cwd") == tmp_path
        return subprocess.CompletedProcess(command, 0, stdout, "")

    monkeypatch.setattr(ledger.subprocess, "run", official_preview)

    rows = ledger.scan_stale_previews(tmp_path)

    assert rows == [
        {
            "path": str(stale[0].path),
            "size": stale[0].size,
            "reason": stale[0].reason,
        }
    ]


def test_pr_readiness_handles_merged_closed_and_incomplete_checks() -> None:
    base = {
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "isDraft": False,
        "reviewDecision": "APPROVED",
        "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
    }

    assert ledger.is_mergeable_pr(cast(dict[str, object], dict(base)))
    assert not ledger.is_mergeable_pr({**base, "state": "MERGED"})
    assert not ledger.is_mergeable_pr({**base, "state": "CLOSED"})
    assert not ledger.is_mergeable_pr({**base, "reviewDecision": "REVIEW_REQUIRED"})
    assert not ledger.is_mergeable_pr({**base, "statusCheckRollup": [{"status": "IN_PROGRESS"}]})


def test_pr_readiness_rejects_check_success_for_a_different_head() -> None:
    raw: dict[str, object] = {
        "number": 10,
        "title": "Open",
        "url": "https://github.com/example/repo/pull/10",
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "isDraft": False,
        "reviewDecision": "APPROVED",
        "headRefOid": "pr-head-1",
        "statusCheckRollup": [
            {"status": "COMPLETED", "conclusion": "SUCCESS", "headSha": "other-head"}
        ],
    }
    mismatched = ledger._normalize_pr(raw)  # pyright: ignore[reportPrivateUsage]
    assert mismatched is not None
    assert mismatched["prDetailsStatus"] == "DETAILED"
    assert not ledger.is_mergeable_pr(mismatched)

    raw["statusCheckRollup"] = [
        {"status": "COMPLETED", "conclusion": "SUCCESS", "headSha": "pr-head-1"}
    ]
    matching = ledger._normalize_pr(raw)  # pyright: ignore[reportPrivateUsage]
    assert matching is not None
    assert matching["prDetailsStatus"] == "DETAILED"
    assert ledger.is_mergeable_pr(matching)


@pytest.mark.parametrize(
    "change",
    [
        {"prDetailsStatus": "SUMMARY"},
        {"prDetailsStatus": "DETAILED"},
        {"prDetailsIssue": "HEAD_IDENTITY_MISMATCH"},
        {"headRefOid": "pr-head-1", "checksHeadOid": "other-head"},
        {"headRefOid": "pr-head-1", "headSha": "other-head"},
        {"headSha": "pr-head-1"},
        {"statusCheckRollup": []},
        {"statusCheckRollup": [None]},
        {"statusCheckRollup": [{"status": "COMPLETED", "conclusion": "FAILURE"}]},
        {"statusCheckRollup": [{"status": "COMPLETED", "conclusion": "CANCELLED"}]},
        {"statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SKIPPED"}]},
        {"statusCheckRollup": [{"status": "IN_PROGRESS", "conclusion": None}]},
        {"statusCheckRollup": [{"status": "PENDING", "conclusion": None}]},
    ],
)
def test_pr_readiness_rejects_unverified_or_non_success_evidence(change: dict[str, object]) -> None:
    base: dict[str, object] = {
        "state": "OPEN",
        "mergeable": "MERGEABLE",
        "isDraft": False,
        "reviewDecision": "APPROVED",
        "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
    }
    assert not ledger.is_mergeable_pr({**base, **change})


def test_fetch_prs_joins_light_history_with_open_checks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    responses = [
        [
            {
                "number": 7,
                "title": "Open",
                "url": "https://github.com/example/repo/pull/7",
                "state": "OPEN",
                "headRefOid": "open-head",
            },
            {
                "number": 1053,
                "title": "Merged successor",
                "url": "https://github.com/example/repo/pull/1053",
                "state": "MERGED",
                "headRefOid": "merged-head",
            },
            {
                "number": 1047,
                "title": "Closed original",
                "url": "https://github.com/example/repo/pull/1047",
                "state": "CLOSED",
                "headRefOid": "closed-head",
            },
            {
                "number": 10,
                "title": "Missing body",
                "url": "https://github.com/example/repo/pull/10",
                "state": "CLOSED",
                "headRefOid": "missing-body-head",
            },
        ],
        [
            {
                "number": 7,
                "title": "Open",
                "url": "https://github.com/example/repo/pull/7",
                "state": "OPEN",
                "isDraft": False,
                "mergeable": "MERGEABLE",
                "reviewDecision": "APPROVED",
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                "headRefOid": "open-head",
            }
        ],
    ]
    detail_responses = {
        1047: {
            "number": 1047,
            "title": "Closed original",
            "url": "https://github.com/example/repo/pull/1047",
            "state": "CLOSED",
            "headRefOid": "closed-head",
            "body": "Superseded by #1053",
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        },
        1053: {
            "number": 1053,
            "title": "Merged successor",
            "url": "https://github.com/example/repo/pull/1053",
            "state": "MERGED",
            "headRefOid": "merged-head",
            "body": "Supersedes #1047",
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
        },
    }
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[1:3] == ["pr", "list"]:
            state = command[4]
            payload = responses[0 if state == "all" else 1]
        else:
            payload = detail_responses[int(command[3])]
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr(ledger.subprocess, "run", fake_run)
    prs, error = ledger.fetch_pull_requests(tmp_path, linked_pr_numbers=[1047])

    assert error is None
    assert prs is not None and len(prs) == 4
    indexed = {cast(int, pr["number"]): pr for pr in prs}
    assert ledger.is_mergeable_pr(indexed[7])
    assert not ledger.is_mergeable_pr(indexed[1053])
    assert not ledger.is_mergeable_pr(indexed[1047])
    list_commands = [command for command in commands if command[1:3] == ["pr", "list"]]
    assert [command[4] for command in list_commands] == ["all", "open"]
    assert all(command[6] == "1000" for command in list_commands)
    assert "body" not in list_commands[0][8] and "headRefOid" in list_commands[0][8]
    assert "body" not in list_commands[1][8] and "headRefOid" in list_commands[1][8]
    assert "statusCheckRollup" in list_commands[1][8]
    assert {command[3] for command in commands if command[1:3] == ["pr", "view"]} == {
        "1047",
        "1053",
    }
    assert all("body" in command[5] for command in commands if command[1:3] == ["pr", "view"])
    assert "body" not in indexed[1053]
    assert indexed[1047]["replacementReferences"] == [
        {"relation": "superseded by", "number": 1053, "repository": None}
    ]
    assert indexed[1047]["replacementReferencesStatus"] == "AVAILABLE"
    assert indexed[10]["replacementReferencesStatus"] == "UNKNOWN"
    assert "body" not in indexed[10]

    digest = ledger.build_digest(
        [
            {
                "code": "sample",
                "status": "BLOCKED",
                "next_step": "等待 CI 通過後核對剩餘驗收",
                "pr": 1047,
            }
        ],
        prs,
        [],
        now=datetime(2026, 12, 25, 12, tzinfo=UTC),
        previous={},
        pr_stale=False,
    )
    sample = cast(dict[str, object], digest["tasks"][0])
    assert sample["original_pr"] == 1047
    assert sample["effective_pr"] == 1053
    assert sample["replacement_status"] == "VERIFIED"
    assert sample["delivery_status"] == "MERGED"
    assert sample["pr_ci"] == "PASS"
    assert sample["pr_ci_head_oid"] == "merged-head"
    assert sample["task_status"] == "BLOCKED"
    assert sample["delivery_hint"] == "交付證據已更新，待原線核對剩餘驗收"  # noqa: RUF001

    missing_body = cast(
        dict[str, object],
        ledger.build_digest(
            [{"code": "missing-body", "status": "BLOCKED", "pr": 10}],
            prs,
            [],
            now=datetime(2026, 12, 25, 12, tzinfo=UTC),
            previous={},
            pr_stale=False,
        )["tasks"][0],
    )
    assert missing_body["replacement_status"] == "UNKNOWN"


def test_linked_pr_detail_lookup_is_capped(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    summaries = [
        {
            "number": number,
            "title": f"PR {number}",
            "url": f"https://github.com/example/repo/pull/{number}",
            "state": "CLOSED",
            "headRefOid": f"head-{number}",
        }
        for number in [*range(1, 21), *range(2001, 2021)]
    ]
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[1:3] == ["pr", "list"]:
            payload: object = summaries if command[4] == "all" else []
        else:
            number = int(command[3])
            body = (
                f"Superseded by #{2000 + number}"
                if number <= 20
                else f"Supersedes #{number - 2000}"
            )
            payload = {
                "number": number,
                "title": f"PR {number}",
                "url": f"https://github.com/example/repo/pull/{number}",
                "state": "CLOSED",
                "headRefOid": f"head-{number}",
                "body": body,
                "statusCheckRollup": [],
            }
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr(ledger.subprocess, "run", fake_run)
    prs, error = ledger.fetch_pull_requests(tmp_path, linked_pr_numbers=list(range(1, 31)))

    assert error is None and prs is not None
    views = [command for command in commands if command[1:3] == ["pr", "view"]]
    viewed_numbers = {int(command[3]) for command in views}
    assert set(range(1, 21)).issubset(viewed_numbers)
    replacement_views = viewed_numbers.difference(range(1, 21))
    assert len(replacement_views) == 4
    assert replacement_views.issubset(set(range(2001, 2021)))
    assert len(views) == ledger.MAX_LINKED_PR_DETAIL_READS


@pytest.mark.parametrize("link_kind", ["progress", "branch"])
def test_progress_and_branch_links_fetch_replacement_details(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, link_kind: str
) -> None:
    scratch_root = tmp_path / ".task-data" / "_scratch"
    task_path = scratch_root / "task-a"
    task_path.mkdir(parents=True)
    task: dict[str, object] = {"code": f"task-{link_kind}", "status": "BLOCKED"}
    if link_kind == "progress":
        (task_path / "progress.md").write_text(
            "PR #1047 is the original change.\n", encoding="utf-8"
        )
        task["task_path"] = str(task_path)
        task["owner"] = {}
    else:
        task["owner"] = {"branch": "feature/old"}

    summaries = [
        {
            "number": 1047,
            "title": "Original",
            "url": "https://github.com/example/repo/pull/1047",
            "state": "CLOSED",
            "headRefName": "feature/old",
            "headRefOid": "old-head",
        },
        {
            "number": 1053,
            "title": "Replacement",
            "url": "https://github.com/example/repo/pull/1053",
            "state": "MERGED",
            "headRefName": "feature/new",
            "headRefOid": "new-head",
        },
    ]
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[1:3] == ["pr", "list"]:
            payload: object = summaries if command[4] == "all" else []
        elif command[3] == "1047":
            payload = {
                **summaries[0],
                "body": "Superseded by #1053",
                "statusCheckRollup": [],
            }
        else:
            payload = {
                **summaries[1],
                "body": "Supersedes #1047",
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            }
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr(ledger.subprocess, "run", fake_run)
    prs, error = ledger.fetch_pull_requests(
        tmp_path,
        linked_pr_numbers=ledger._linked_pr_numbers(  # pyright: ignore[reportPrivateUsage]
            [task], scratch_root=scratch_root
        ),
        linked_pr_branches=ledger._linked_pr_branches([task]),  # pyright: ignore[reportPrivateUsage]
        linked_pr_progress_numbers=(
            ledger._linked_progress_pr_numbers(  # pyright: ignore[reportPrivateUsage]
                [task], scratch_root=scratch_root
            )
            if link_kind == "progress"
            else []
        ),
    )

    assert error is None and prs is not None
    viewed = {int(command[3]) for command in commands if command[1:3] == ["pr", "view"]}
    assert viewed == {1047, 1053}
    linked_pr, ambiguous_link, is_linked = ledger._linked_pr(  # pyright: ignore[reportPrivateUsage]
        task,
        prs=prs,
        scratch_root=scratch_root,
        fallback_pr=1047 if link_kind == "progress" else None,
    )
    assert is_linked and not ambiguous_link and linked_pr is not None
    assert linked_pr["number"] == 1047
    row = ledger.build_digest(
        [{"code": task["code"], "status": "BLOCKED", "pr": 1047}],
        prs,
        [],
        now=datetime(2026, 12, 25, 12, tzinfo=UTC),
        previous={},
        pr_stale=False,
    )["tasks"][0]
    assert row["original_pr"] == 1047
    assert row["effective_pr"] == 1053
    assert row["replacement_status"] == "VERIFIED"


def test_ambiguous_branch_and_stale_pr_snapshot_keep_replacement_unknown() -> None:
    now = datetime(2026, 12, 25, 12, tzinfo=UTC)
    ambiguous = [
        {
            "number": number,
            "state": "CLOSED",
            "url": f"https://github.com/example/repo/pull/{number}",
            "headRefName": "feature/duplicate",
            "body": "Superseded by #1053",
            "replacementReferences": [
                {"relation": "superseded by", "number": 1053, "repository": None}
            ],
            "replacementReferencesStatus": "AVAILABLE",
            "prDetailsStatus": "DETAILED",
        }
        for number in (1047, 1048)
    ]
    branch_row = ledger.build_digest(
        [
            {
                "code": "ambiguous-branch",
                "status": "BLOCKED",
                "branch": "feature/duplicate",
            }
        ],
        ambiguous,
        [],
        now=now,
        previous={},
        pr_stale=False,
    )["tasks"][0]
    assert branch_row["replacement_status"] == "UNKNOWN"
    assert branch_row["effective_pr"] is None

    stale_row = ledger.build_digest(
        [{"code": "stale-progress", "status": "BLOCKED", "pr": 1047}],
        ambiguous,
        [],
        now=now,
        previous={},
        pr_stale=True,
    )["tasks"][0]
    assert stale_row["replacement_status"] == "UNKNOWN"
    assert stale_row["effective_pr"] is None


def test_preferred_owner_pr_suppresses_lower_priority_branch_and_progress_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch_root = tmp_path / ".task-data" / "_scratch"
    task_path = scratch_root / "task-a"
    task_path.mkdir(parents=True)
    (task_path / "progress.md").write_text("PR #9999 was an older attempt.\n", encoding="utf-8")
    task: dict[str, object] = {
        "code": "preferred-pr",
        "status": "BLOCKED",
        "task_path": str(task_path),
        "owner": {"pr": 1047, "branch": "feature/stale-branch"},
    }
    summaries = [
        {
            "number": 1047,
            "title": "Preferred original",
            "url": "https://github.com/example/repo/pull/1047",
            "state": "CLOSED",
            "headRefName": "feature/current",
            "headRefOid": "preferred-head",
        },
        {
            "number": 1053,
            "title": "Verified successor",
            "url": "https://github.com/example/repo/pull/1053",
            "state": "MERGED",
            "headRefName": "feature/replacement",
            "headRefOid": "replacement-head",
        },
        {
            "number": 9999,
            "title": "Lower priority progress reference",
            "url": "https://github.com/example/repo/pull/9999",
            "state": "CLOSED",
            "headRefName": "feature/stale-branch",
            "headRefOid": "stale-head",
        },
    ]
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[1:3] == ["pr", "list"]:
            payload: object = summaries if command[4] == "all" else []
        elif command[3] == "1047":
            payload = {
                **summaries[0],
                "body": "Superseded by #1053",
                "statusCheckRollup": [],
            }
        elif command[3] == "1053":
            payload = {
                **summaries[1],
                "body": "Supersedes #1047",
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            }
        else:
            raise AssertionError(f"unexpected detail lookup: {command[3]}")
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr(ledger.subprocess, "run", fake_run)
    direct_numbers = ledger._linked_pr_numbers(  # pyright: ignore[reportPrivateUsage]
        [task], scratch_root=scratch_root
    )
    branches = ledger._linked_pr_branches([task])  # pyright: ignore[reportPrivateUsage]
    assert direct_numbers == [1047]
    assert branches == []
    prs, error = ledger.fetch_pull_requests(
        tmp_path, linked_pr_numbers=direct_numbers, linked_pr_branches=branches
    )

    assert error is None and prs is not None
    viewed = {int(command[3]) for command in commands if command[1:3] == ["pr", "view"]}
    assert viewed == {1047, 1053}
    row = ledger.build_digest(
        [{"code": "preferred-pr", "status": "BLOCKED", "pr": 1047}],
        prs,
        [],
        now=datetime(2026, 12, 25, 12, tzinfo=UTC),
        previous={},
        pr_stale=False,
    )["tasks"][0]
    assert row["replacement_status"] == "VERIFIED"
    assert row["effective_pr"] == 1053


def test_branch_link_does_not_read_progress_in_the_unbounded_live_status_path(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    task: ledger.JsonObject = {
        "code": "branch-linked",
        "owner": {"branch": "feature/current"},
    }
    summary: ledger.JsonObject = {
        "number": 1047,
        "title": "Current branch PR",
        "url": "https://github.com/example/repo/pull/1047",
        "state": "OPEN",
        "headRefName": "feature/current",
        "headRefOid": "head-1047",
    }

    def unexpected_progress_read(
        _task: ledger.JsonObject, *, scratch_root: Path
    ) -> tuple[int | None, bool]:
        raise AssertionError(f"unbounded progress read at {scratch_root}")

    monkeypatch.setattr(ledger, "_progress_pr_reference", unexpected_progress_read)
    linked, ambiguous, has_link = ledger._linked_pr(  # pyright: ignore[reportPrivateUsage]
        task, prs=[summary], scratch_root=tmp_path
    )
    assert linked == summary
    assert not ambiguous and has_link


def test_selected_progress_branch_conflict_stays_unknown() -> None:
    task: ledger.JsonObject = {
        "code": "branch-progress-conflict",
        "pr": None,
        "branch": "feature/current",
        "merged_pr_number": None,
    }
    prs: list[ledger.JsonObject] = [
        {
            "number": 1047,
            "title": "Branch PR",
            "url": "https://github.com/example/repo/pull/1047",
            "state": "OPEN",
            "headRefName": "feature/current",
            "headRefOid": "head-1047",
        },
        {
            "number": 999,
            "title": "Progress PR",
            "url": "https://github.com/example/repo/pull/999",
            "state": "OPEN",
            "headRefName": "feature/other",
            "headRefOid": "head-999",
        },
    ]
    diagnostics: list[ledger.JsonObject] = []
    ledger._apply_progress_pr_evidence(  # pyright: ignore[reportPrivateUsage]
        [task], {"branch-progress-conflict": 999}, prs, diagnostics=diagnostics
    )
    linked, ambiguous, has_link = ledger._linked_pr(  # pyright: ignore[reportPrivateUsage]
        {"code": "branch-progress-conflict", "owner": {"branch": "feature/current"}},
        prs=prs,
        scratch_root=Path("/unused"),
        fallback_pr=task.get("pr"),
        fallback_branch=task.get("branch"),
        fallback_ambiguous=task.get("pr_link_ambiguous") is True,
    )
    assert diagnostics[0]["status"] == "AMBIGUOUS"
    assert diagnostics[0]["association_status"] == "CONFLICT"
    assert linked is None
    assert ambiguous and has_link


def test_chain_links_and_progress_references_reach_details_beyond_recent_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    scratch = tmp_path / ".task-data" / "_scratch"
    run_root = scratch / "run-guard-20261201"
    run_root.mkdir(parents=True)

    def write_task(
        code: str,
        *,
        pr: int | None,
        outcome: str = "COMPLETED",
        next_step: str = "none",
        progress: str | None = None,
    ) -> None:
        directory = run_root / code
        directory.mkdir()
        owner: dict[str, object] = {
            "code": code,
            "goal": f"goal {code}",
            "created_at": "2026-12-01T10:00:00+00:00",
            "pr": pr,
        }
        (directory / "owner.json").write_text(json.dumps(owner), encoding="utf-8")
        (directory / "DONE").write_text(
            json.dumps(
                {
                    "code": code,
                    "finished_at": "2026-12-01T11:00:00+00:00",
                    "outcome": outcome,
                    "result": "local evidence",
                    "next_step": next_step,
                }
            ),
            encoding="utf-8",
        )
        if progress is not None:
            (directory / "progress.md").write_text(progress, encoding="utf-8")

    for offset in range(35):
        write_task(f"old-{offset:02d}", pr=3000 + offset)
    for number in (1144, 1155, 1156, 1172, 1173):
        write_task(
            f"task-{number}",
            pr=number,
            outcome="BLOCKED",
            next_step="等待 CI 通過後核對",
        )
    write_task(
        "CLR2",
        pr=None,
        outcome="BLOCKED",
        next_step="等待 CI 通過後核對",
        progress="branch codex/clr2-pr-983\n\nPR #983 current evidence.\n",
    )
    required_numbers = (1144, 1155, 1156, 1172, 1173, 983)
    numbers = [*required_numbers, *range(3000, 3035)]
    summaries: list[dict[str, object]] = []
    open_summaries: list[dict[str, object]] = []
    details: dict[int, dict[str, object]] = {}
    for number in numbers:
        state = "OPEN" if number in {1172, 1173} else "MERGED"
        row: dict[str, object] = {
            "number": number,
            "title": f"PR {number}",
            "url": f"https://github.com/example/repo/pull/{number}",
            "state": state,
            "headRefOid": f"head-{number}",
            "headRefName": f"branch-{number}",
            "updatedAt": "2026-12-27T11:00:00Z",
            "mergedAt": "2026-12-27T11:00:00Z" if state == "MERGED" else None,
        }
        summaries.append(row)
        if state == "OPEN":
            open_summaries.append(
                {
                    **row,
                    "isDraft": False,
                    "mergeable": "MERGEABLE",
                    "reviewDecision": "APPROVED",
                    "statusCheckRollup": [
                        {
                            "status": "COMPLETED",
                            "conclusion": "SUCCESS",
                            "headRefOid": f"head-{number}",
                        }
                    ],
                }
            )
        details[number] = {
            **row,
            "isDraft": False,
            "mergeable": "MERGEABLE" if state == "OPEN" else "UNKNOWN",
            "reviewDecision": "APPROVED" if state == "OPEN" else "REVIEW_REQUIRED",
            "statusCheckRollup": [
                {
                    "status": "COMPLETED",
                    "conclusion": "SUCCESS",
                    "headRefOid": f"head-{number}",
                }
            ],
            "body": "",
        }

    detail_calls: list[int] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[:3] == ["gh", "pr", "list"]:
            payload: object = summaries if command[4] == "all" else open_summaries
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
        if command[:3] == ["gh", "pr", "view"]:
            number = int(command[3])
            detail_calls.append(number)
            return subprocess.CompletedProcess(command, 0, json.dumps(details[number]), "")
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(ledger.subprocess, "run", fake_run)

    def no_worktrees(_root: Path) -> dict[str, Path]:
        return {}

    monkeypatch.setattr(ledger, "scan_worktree_paths", no_worktrees)
    output_root = scratch / "l4pe1-integrated-output"
    ledger.update_page(
        repo_root=tmp_path,
        scratch_root=scratch,
        ledger_dir=scratch / "ledger",
        output_root=output_root,
        now=now,
        free_bytes_reader=lambda _root: 20 * ledger.GIB,
        boot_time_reader=lambda: now - timedelta(hours=1),
    )

    state = json.loads((output_root / "state.json").read_text(encoding="utf-8"))
    rows = {str(row["code"]): row for row in state["digest"]["tasks"]}
    assert state["task_count"] == 41
    for number in (1144, 1155, 1156, 1172, 1173):
        row = rows[f"task-{number}"]
        assert row["original_pr"] == number
        assert row["pr_ci"] == "PASS"
        assert row["pr_ci_head_oid"] == f"head-{number}"
    clr2 = rows["CLR2"]
    assert clr2["original_pr"] == 983
    assert clr2["pr_ci"] == "PASS"
    assert clr2["pr_ci_head_oid"] == "head-983"
    diagnostics = state["pr_lookup_diagnostics"]
    fetch_diagnostics = cast(dict[str, object], diagnostics["fetch"])
    assert cast(int, fetch_diagnostics["direct_selected"]) <= 20
    assert cast(int, fetch_diagnostics["detail_attempts"]) <= 24
    assert fetch_diagnostics["max_parallel"] == 4
    assert len(detail_calls) <= 24
    clr2_owner = json.loads((run_root / "CLR2" / "owner.json").read_text(encoding="utf-8"))
    assert clr2_owner["pr"] is None


def test_pr_detail_cache_requires_exact_head_updated_at_and_freshness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    summary: ledger.JsonObject = {
        "number": 10,
        "title": "Merged",
        "url": "https://github.com/example/repo/pull/10",
        "state": "MERGED",
        "headRefOid": "head-10",
        "updatedAt": "2026-12-27T11:00:00Z",
    }
    cached: ledger.JsonObject = {
        **summary,
        "statusCheckRollup": [
            {"status": "COMPLETED", "conclusion": "SUCCESS", "headRefOid": "head-10"}
        ],
        "replacementReferences": [],
        "replacementReferencesStatus": "AVAILABLE",
        "prDetailsStatus": "DETAILED",
        "prDetailObservedAt": (now - timedelta(minutes=30)).isoformat(),
    }
    detail_calls: list[int] = []

    def fake_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[:3] == ["gh", "pr", "list"]:
            payload: object = [summary] if command[4] == "all" else []
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
        if command[:3] == ["gh", "pr", "view"]:
            detail_calls.append(int(command[3]))
            return subprocess.CompletedProcess(command, 1, "", "API rate limit exceeded")
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(ledger.subprocess, "run", fake_run)
    diagnostics: list[ledger.JsonObject] = []
    prs, error = ledger.fetch_pull_requests(
        tmp_path,
        linked_pr_numbers=[10],
        cached_prs=[cached],
        now=now,
        diagnostics=diagnostics,
    )
    assert error is None and prs is not None
    assert detail_calls == []
    assert diagnostics[0]["cache_hits"] == 1
    indexed = {cast(int, pr["number"]): pr for pr in prs}
    assert indexed[10]["statusCheckRollup"] == cached["statusCheckRollup"]
    assert indexed[10]["checksHeadOid"] is None

    other_summary: ledger.JsonObject = {
        **summary,
        "number": 11,
        "title": "Not selected",
        "url": "https://github.com/example/repo/pull/11",
        "headRefOid": "head-11",
    }

    def cached_test_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        if command[:3] == ["gh", "pr", "list"]:
            payload: object = [summary, other_summary] if command[4] == "all" else []
            return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")
        if command[:3] == ["gh", "pr", "view"]:
            detail_calls.append(int(command[3]))
            return subprocess.CompletedProcess(command, 1, "", "API rate limit exceeded")
        raise AssertionError(f"unexpected command: {command}")

    monkeypatch.setattr(
        ledger.subprocess,
        "run",
        cached_test_run,
    )
    diagnostics = []
    prs, error = ledger.fetch_pull_requests(
        tmp_path,
        linked_pr_numbers=[11],
        cached_prs=[cached],
        now=now,
        diagnostics=diagnostics,
    )
    assert error is None and prs is not None
    assert diagnostics[0]["cache_hits"] == 1
    retained = {cast(int, pr["number"]): pr for pr in prs}[10]
    assert retained["prDetailsStatus"] == "DETAILED"
    assert retained["statusCheckRollup"] == cached["statusCheckRollup"]

    expired: ledger.JsonObject = {
        **cached,
        "prDetailObservedAt": (now - timedelta(hours=2)).isoformat(),
    }
    diagnostics = []
    prs, error = ledger.fetch_pull_requests(
        tmp_path,
        linked_pr_numbers=[10],
        cached_prs=[expired],
        now=now,
        diagnostics=diagnostics,
    )
    assert error is None and prs is not None
    assert detail_calls == [11, 10]
    assert diagnostics[0]["cache_miss_reasons"] == {"CACHE_EXPIRED": 1}
    assert diagnostics[0]["detail_failure_reasons"] == {"RATE_LIMITED": 1}
    stale = {cast(int, pr["number"]): pr for pr in prs}[10]
    row = ledger.build_digest(
        [{"code": "stale-detail", "status": "BLOCKED", "pr": 10}],
        prs,
        [],
        now=now,
        previous={},
        pr_stale=False,
    )["tasks"][0]
    assert stale["prDetailsStatus"] == "SUMMARY"
    assert row["pr_ci"] == "UNKNOWN"


def test_direct_link_rotation_advances_across_old_history() -> None:
    records: list[ledger.JsonObject] = [
        {"code": f"old-{number}", "status": "COMPLETED", "pr": number} for number in range(1, 501)
    ]
    first = ledger._linked_pr_numbers(  # pyright: ignore[reportPrivateUsage]
        records,
        scratch_root=Path("/unused"),
        now=datetime(2026, 12, 27, 12, 0, tzinfo=UTC),
    )
    next_hour = ledger._linked_pr_numbers(  # pyright: ignore[reportPrivateUsage]
        records,
        scratch_root=Path("/unused"),
        now=datetime(2026, 12, 27, 13, 0, tzinfo=UTC),
    )
    assert len(first) == len(next_hour) == 500
    assert set(first[:20]) != set(next_hour[:20])
    assert len(set(first[:20]) | set(next_hour[:20])) == 40


def test_bounded_progress_rotation_covers_old_candidates_across_slots() -> None:
    records: list[ledger.JsonObject] = [{"code": f"old-{number:03d}"} for number in range(250)]
    samples = [
        ledger._bounded_rotated_sample(  # pyright: ignore[reportPrivateUsage]
            records,
            limit=100,
            now=datetime(2026, 12, 27, hour, 0, tzinfo=UTC),
        )
        for hour in (12, 13, 14)
    ]
    assert all(len(sample) == 100 for sample in samples)
    sampled_codes: set[str] = set()
    for sample in samples:
        for record in sample:
            code = record.get("code")
            assert isinstance(code, str)
            sampled_codes.add(code)
    assert len(sampled_codes) == 250


def test_progress_rotation_reaches_an_unselected_old_reference_within_its_cycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / ".task-data" / "_scratch"
    scratch.mkdir(parents=True)
    codes = [*(f"A{number:03d}" for number in range(101)), "CLR2"]
    records: list[ledger.JsonObject] = []
    for code in codes:
        directory = scratch / code
        directory.mkdir(parents=True)
        records.append({"code": code, "task_path": str(directory), "owner": {}})
    clr2_directory = scratch / "CLR2"
    (clr2_directory / "progress.md").write_text(
        "PR #983 is the exact existing release evidence.\n", encoding="utf-8"
    )

    start = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    initial_offset = next(
        offset
        for offset in range(len(codes))
        if "CLR2"
        not in {
            cast(str, row["code"])
            for row in ledger._bounded_rotated_sample(  # pyright: ignore[reportPrivateUsage]
                [{"code": code} for code in sorted(codes)],
                limit=80,
                now=start + timedelta(hours=offset),
            )
        }
    )
    original_reader = ledger._progress_pr_reference  # pyright: ignore[reportPrivateUsage]
    read_counts: list[int] = []

    def count_read(task: ledger.JsonObject, *, scratch_root: Path) -> tuple[int | None, bool]:
        read_counts.append(1)
        return original_reader(task, scratch_root=scratch_root)

    monkeypatch.setattr(ledger, "_progress_pr_reference", count_read)
    initial_now = start + timedelta(hours=initial_offset)
    first_evidence: dict[str, int | None] = {}
    first_diagnostics: list[ledger.JsonObject] = []
    ledger._linked_progress_pr_numbers(  # pyright: ignore[reportPrivateUsage]
        records,
        scratch_root=scratch,
        now=initial_now,
        evidence=first_evidence,
        diagnostics=first_diagnostics,
    )
    first_row = next(row for row in first_diagnostics if row.get("code") == "CLR2")
    assert first_row["status"] == "UNSELECTED"
    assert len(read_counts) <= ledger.MAX_PROGRESS_PR_REFERENCE_READS

    found = False
    for slot in range(1, len(codes) + 1):
        evidence: dict[str, int | None] = {}
        diagnostics: list[ledger.JsonObject] = []
        numbers = ledger._linked_progress_pr_numbers(  # pyright: ignore[reportPrivateUsage]
            records,
            scratch_root=scratch,
            now=initial_now + timedelta(hours=slot),
            evidence=evidence,
            diagnostics=diagnostics,
        )
        assert len(evidence) <= ledger.MAX_PROGRESS_PR_REFERENCE_READS
        if evidence.get("CLR2") == 983:
            assert 983 in numbers
            clr2 = next(row for row in diagnostics if row.get("code") == "CLR2")
            assert clr2["selection_status"] == "SELECTED"
            assert clr2["evidence_status"] == "UNIQUE_REFERENCE"
            found = True
            break
    assert found


@pytest.mark.parametrize(
    ("change", "expected_issue"),
    [
        ({"headSha": "different-head"}, "HEAD_IDENTITY_MISMATCH"),
        (
            {"statusCheckRollup": [{"status": "COMPLETED", "conclusion": {"state": "SUCCESS"}}]},
            "MALFORMED_CHECKS",
        ),
        ({"headRefOid": 123}, "HEAD_MISSING_OR_MALFORMED"),
    ],
)
def test_malformed_head_or_check_evidence_never_becomes_ci_pass(
    change: dict[str, object], expected_issue: str
) -> None:
    raw: dict[str, object] = {
        "number": 10,
        "title": "Merged",
        "url": "https://github.com/example/repo/pull/10",
        "state": "MERGED",
        "headRefOid": "head-10",
        "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
    }
    raw.update(change)
    pr = ledger._normalize_pr(raw)  # pyright: ignore[reportPrivateUsage]
    assert pr is not None
    assert pr["prDetailsStatus"] == "SUMMARY"
    assert pr["prDetailsIssue"] == expected_issue
    row = ledger.build_digest(
        [{"code": "malformed", "status": "BLOCKED", "pr": 10}],
        [pr],
        [],
        now=datetime(2026, 12, 27, 12, tzinfo=UTC),
        previous={},
        pr_stale=False,
    )["tasks"][0]
    assert row["pr_ci"] == "UNKNOWN"


def test_detail_budget_reserves_slots_for_progress_and_branch_sources(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    summaries = [
        {
            "number": number,
            "title": f"PR {number}",
            "url": f"https://github.com/example/repo/pull/{number}",
            "state": "MERGED",
            "headRefOid": f"head-{number}",
            "headRefName": "feature/branch-source" if number == 9003 else f"branch-{number}",
            "updatedAt": "2026-12-27T11:00:00Z",
        }
        for number in [*range(1, 31), 9001, 9002, 9003]
    ]
    commands: list[list[str]] = []

    def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        commands.append(command)
        if command[:3] == ["gh", "pr", "list"]:
            payload: object = summaries if command[4] == "all" else []
        else:
            number = int(command[3])
            selected = next(pr for pr in summaries if pr["number"] == number)
            payload = {
                **selected,
                "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
                "body": "",
            }
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr(ledger.subprocess, "run", fake_run)
    diagnostics: list[ledger.JsonObject] = []
    prs, error = ledger.fetch_pull_requests(
        tmp_path,
        linked_pr_numbers=list(range(1, 31)),
        linked_pr_progress_numbers=[9001, 9002],
        linked_pr_branches=["feature/branch-source"],
        now=datetime(2026, 12, 27, 12, tzinfo=UTC),
        diagnostics=diagnostics,
    )
    assert error is None and prs is not None
    viewed = {int(command[3]) for command in commands if command[:3] == ["gh", "pr", "view"]}
    assert {9001, 9002, 9003}.issubset(viewed)
    assert len(viewed) == cast(int, diagnostics[0]["detail_attempts"])
    assert diagnostics[0]["direct_selected"] == 20
    assert cast(int, diagnostics[0]["detail_attempts"]) <= 24
    assert diagnostics[0]["progress_candidates"] == 2
    assert diagnostics[0]["branch_candidates"] == 1


def test_priority_groups_interleave_into_the_fixed_direct_detail_budget() -> None:
    records: list[ledger.JsonObject] = []
    for number in range(60):
        records.append(
            {
                "code": f"blocked-{number:02d}",
                "status": "BLOCKED",
                "next_step": "wait for CI",
                "pr": number + 1,
            }
        )
        records.append(
            {"code": f"completed-{number:02d}", "status": "COMPLETED", "pr": 1001 + number}
        )

    selected_by_priority: dict[int, set[int]] = {0: set(), 3: set()}
    start = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    for slot in range(60):
        ordered = ledger._linked_pr_numbers(  # pyright: ignore[reportPrivateUsage]
            records,
            scratch_root=Path("/unused"),
            now=start + timedelta(hours=slot),
        )
        selected = ordered[: ledger.MAX_DIRECT_PR_DETAIL_READS]
        assert len(selected) == ledger.MAX_DIRECT_PR_DETAIL_READS
        assert any(number < 1000 for number in selected)
        assert any(number > 1000 for number in selected)
        selected_by_priority[0].update(number for number in selected if number < 1000)
        selected_by_priority[3].update(number for number in selected if number > 1000)

    assert selected_by_priority[0] == set(range(1, 61))
    assert selected_by_priority[3] == set(range(1001, 1061))


def test_low_priority_replacement_is_detailed_within_bounded_pr_budget(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tasks: list[ledger.JsonObject] = [
        {
            "code": f"blocked-{number:02d}",
            "status": "BLOCKED",
            "next_step": "wait for CI",
            "pr": number,
        }
        for number in range(1, 61)
    ]
    tasks.append({"code": "LDX2", "status": "COMPLETED", "pr": 1047})
    numbers = ledger._linked_pr_numbers(  # pyright: ignore[reportPrivateUsage]
        tasks, scratch_root=tmp_path, now=datetime(2026, 12, 27, 12, tzinfo=UTC)
    )
    pr_numbers = [*numbers, 1053]
    summaries = [
        {
            "number": number,
            "title": f"PR {number}",
            "url": f"https://github.com/example/repo/pull/{number}",
            "state": "MERGED" if number == 1053 else "CLOSED",
            "headRefOid": f"head-{number}",
            "headRefName": f"branch-{number}",
            "updatedAt": "2026-12-27T11:00:00Z",
        }
        for number in sorted(set(pr_numbers))
    ]
    views: list[int] = []

    def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[:3] == ["gh", "pr", "list"]:
            payload: object = summaries if command[4] == "all" else []
        elif command[:3] == ["gh", "pr", "view"]:
            number = int(command[3])
            views.append(number)
            summary = next(pr for pr in summaries if pr["number"] == number)
            body = (
                "Superseded by #1053"
                if number == 1047
                else "Supersedes #1047"
                if number == 1053
                else ""
            )
            payload = {
                **summary,
                "body": body,
                "statusCheckRollup": [],
            }
        else:
            raise AssertionError(f"unexpected command: {command}")
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr(ledger.subprocess, "run", fake_run)
    diagnostics: list[ledger.JsonObject] = []
    prs, error = ledger.fetch_pull_requests(
        tmp_path,
        linked_pr_numbers=numbers,
        now=datetime(2026, 12, 27, 12, tzinfo=UTC),
        diagnostics=diagnostics,
    )

    assert error is None and prs is not None
    assert 1047 in views and 1053 in views
    assert len(views) <= ledger.MAX_LINKED_PR_DETAIL_READS
    assert diagnostics[0]["direct_selected"] == ledger.MAX_DIRECT_PR_DETAIL_READS
    row = ledger.build_digest(
        [
            {
                "code": "LDX2",
                "status": "BLOCKED",
                "next_step": "await original acceptance",
                "pr": 1047,
            }
        ],
        prs,
        [],
        now=datetime(2026, 12, 27, 12, tzinfo=UTC),
        previous={},
        pr_stale=False,
    )["tasks"][0]
    assert row["original_pr"] == 1047
    assert row["effective_pr"] == 1053
    assert row["replacement_status"] == "VERIFIED"
    assert row["task_status"] == "BLOCKED"


@pytest.mark.parametrize(
    ("old_body", "successor_body", "extra_body", "direct_numbers"),
    [
        ("Superseded by #1053", "", "", [1047]),
        ("Superseded by #1053", "Supersedes #1047; Superseded by #1047", "", [1047]),
        ("Superseded by other/repo#1053", "Supersedes #1047", "", [1047]),
        (
            "Superseded by #1053; Superseded by #1054",
            "Supersedes #1047",
            "Supersedes #1047",
            [1047],
        ),
        ("Superseded by #1053", "Supersedes #1047", "Supersedes #1047", [1047, 1054]),
    ],
)
def test_page_details_keep_unverified_replacement_links_unknown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    old_body: str,
    successor_body: str,
    extra_body: str,
    direct_numbers: list[int],
) -> None:
    summaries = [
        {
            "number": number,
            "title": f"PR {number}",
            "url": f"https://github.com/example/repo/pull/{number}",
            "state": "CLOSED" if number != 1053 else "MERGED",
            "headRefOid": f"head-{number}",
        }
        for number in (1047, 1053, 1054)
    ]
    bodies = {1047: old_body, 1053: successor_body, 1054: extra_body}

    def fake_run(command: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        if command[:3] == ["gh", "pr", "list"]:
            payload: object = summaries if command[4] == "all" else []
        elif command[:3] == ["gh", "pr", "view"]:
            number = int(command[3])
            summary = next(pr for pr in summaries if pr["number"] == number)
            payload = {
                **summary,
                "body": bodies[number],
                "statusCheckRollup": [],
            }
        else:
            raise AssertionError(f"unexpected command: {command}")
        return subprocess.CompletedProcess(command, 0, json.dumps(payload), "")

    monkeypatch.setattr(ledger.subprocess, "run", fake_run)
    prs, error = ledger.fetch_pull_requests(tmp_path, linked_pr_numbers=direct_numbers)
    assert error is None and prs is not None
    row = ledger.build_digest(
        [{"code": "LDX2", "status": "BLOCKED", "pr": 1047}],
        prs,
        [],
        now=datetime(2026, 12, 27, 12, tzinfo=UTC),
        previous={},
        pr_stale=False,
    )["tasks"][0]
    assert row["replacement_status"] == "UNKNOWN"
    assert row["effective_pr"] == 1047


def test_progress_diagnostics_distinguish_unselected_missing_conflicting_and_confirmed(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / ".task-data" / "_scratch"
    scratch.mkdir(parents=True)
    start = datetime(2026, 12, 27, 12, tzinfo=UTC)
    tasks: list[ledger.JsonObject] = []
    directories: dict[str, Path] = {}
    for number in range(102):
        code = f"candidate-{number:03d}"
        directory = scratch / code
        directory.mkdir()
        directories[code] = directory
        tasks.append({"code": code, "task_path": str(directory), "owner": {}})
    selected = ledger._bounded_rotated_sample(  # pyright: ignore[reportPrivateUsage]
        [{"code": str(task["code"])} for task in sorted(tasks, key=lambda row: str(row["code"]))],
        limit=80,
        now=start,
    )
    selected_codes = {str(row["code"]) for row in selected}
    confirmed_code = min(selected_codes)
    empty_code = max(selected_codes)
    unselected_code = min(set(directories).difference(selected_codes))
    (directories[confirmed_code] / "progress.md").write_text("PR #983\n", encoding="utf-8")
    (directories[empty_code] / "progress.md").write_text("No PR reference yet.\n", encoding="utf-8")
    (directories[unselected_code] / "progress.md").write_text(
        "PR #777 is present but must not be read yet.\n", encoding="utf-8"
    )

    conflict_directory = scratch / "branch-conflict"
    conflict_directory.mkdir()
    (conflict_directory / "progress.md").write_text("PR #201\n", encoding="utf-8")
    conflict_task: ledger.JsonObject = {
        "code": "branch-conflict",
        "task_path": str(conflict_directory),
        "owner": {"branch": "feature/current"},
    }
    tasks.append(conflict_task)

    evidence: dict[str, int | None] = {}
    diagnostics: list[ledger.JsonObject] = []
    numbers = ledger._linked_progress_pr_numbers(  # pyright: ignore[reportPrivateUsage]
        tasks,
        scratch_root=scratch,
        now=start,
        evidence=evidence,
        diagnostics=diagnostics,
    )
    assert len(evidence) <= ledger.MAX_PROGRESS_PR_REFERENCE_READS
    assert 777 not in numbers
    assert 983 in numbers and 201 in numbers
    chains: list[ledger.JsonObject] = [
        {
            "code": str(task["code"]),
            "pr": None,
            "branch": "feature/current" if task is conflict_task else None,
            "merged_pr_number": None,
        }
        for task in tasks
        if isinstance(task.get("code"), str) and task["code"] in evidence
    ]
    prs: list[ledger.JsonObject] = [
        {"number": 983, "url": "https://github.com/example/repo/pull/983", "state": "MERGED"},
        {
            "number": 200,
            "url": "https://github.com/example/repo/pull/200",
            "state": "OPEN",
            "headRefName": "feature/current",
        },
        {"number": 201, "url": "https://github.com/example/repo/pull/201", "state": "OPEN"},
    ]
    ledger._apply_progress_pr_evidence(  # pyright: ignore[reportPrivateUsage]
        chains, evidence, prs, diagnostics=diagnostics
    )
    indexed = {str(row["code"]): row for row in diagnostics}
    assert indexed[unselected_code]["status"] == "UNSELECTED"
    assert indexed[unselected_code]["selection_status"] == "UNSELECTED"
    assert indexed[empty_code]["status"] == "NO_EVIDENCE"
    assert indexed[empty_code]["association_status"] == "UNKNOWN"
    assert indexed["branch-conflict"]["status"] == "AMBIGUOUS"
    assert indexed["branch-conflict"]["association_status"] == "CONFLICT"
    assert indexed[confirmed_code]["status"] == "AVAILABLE"
    assert indexed[confirmed_code]["association_status"] == "CONFIRMED"
    assert next(row for row in chains if row["code"] == confirmed_code)["pr"] == 983


def test_cleanup_age_uses_twenty_and_thirty_six_hour_boundaries() -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)

    assert ledger.cleanup_refresh_due(
        {"observed_at": (now - timedelta(hours=20, seconds=1)).isoformat()}, now
    )
    assert not ledger.cleanup_refresh_due(
        {"observed_at": (now - timedelta(hours=20)).isoformat()}, now
    )
    cleanup = {"observed_at": (now - timedelta(hours=37)).isoformat()}
    assert ledger.cleanup_is_expired(cleanup, now)
    future = {"observed_at": (now + timedelta(seconds=1)).isoformat()}
    assert ledger.cleanup_refresh_due(future, now)
    assert ledger.cleanup_is_expired(future, now)


def test_cleanup_freshness_label_distinguishes_refresh_and_expiry_boundaries() -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)

    def observed(hours: int, seconds: int = 0) -> dict[str, object]:
        return {
            "observed_at": (now - timedelta(hours=hours, seconds=seconds)).isoformat(),
            "status": "COMPLETE",
        }

    assert ledger.cleanup_freshness_label(observed(20), now, refresh_failed=False) == "20 小時內"
    assert "待刷新" in ledger.cleanup_freshness_label(observed(20, 1), now, refresh_failed=False)
    assert "待刷新" in ledger.cleanup_freshness_label(observed(36), now, refresh_failed=False)
    assert "過期" in ledger.cleanup_freshness_label(observed(36, 1), now, refresh_failed=False)
    partial = observed(21)
    partial["status"] = "PARTIAL"
    label = ledger.cleanup_freshness_label(partial, now, refresh_failed=True)
    assert "最近刷新失敗" in label
    assert "盤點部分完成" in label
    assert "待刷新" in label
    assert "時間無效" in ledger.cleanup_freshness_label(observed(-1), now, refresh_failed=False)


def test_next_scheduled_update_uses_weekday_weekend_and_cross_midnight_cadence() -> None:
    assert ledger.next_scheduled_update(
        datetime(2026, 12, 28, 8, 30, tzinfo=ledger.TAIPEI)
    ) == datetime(2026, 12, 28, 9, 0, tzinfo=ledger.TAIPEI)
    assert ledger.next_scheduled_update(
        datetime(2026, 12, 26, 10, 0, tzinfo=ledger.TAIPEI)
    ) == datetime(2026, 12, 26, 11, 0, tzinfo=ledger.TAIPEI)
    assert ledger.next_scheduled_update(
        datetime(2026, 12, 26, 17, 30, tzinfo=ledger.TAIPEI)
    ) == datetime(2026, 12, 26, 18, 0, tzinfo=ledger.TAIPEI)
    assert ledger.next_scheduled_update(
        datetime(2026, 12, 27, 23, 0, tzinfo=ledger.TAIPEI)
    ) == datetime(2026, 12, 28, 2, 0, tzinfo=ledger.TAIPEI)
    assert ledger.next_scheduled_update(datetime(2026, 12, 28, 8, 30)) is None
    assert "無法判定" in ledger.schedule_notice(datetime(2026, 12, 28, 8, 30))


def test_space_alerts_latch_once_and_clear_at_twelve_gib() -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    state, alerts = ledger.evaluate_space_alerts({}, now=now, free_bytes=9 * ledger.GIB)
    assert len(alerts) == 1
    again, alerts = ledger.evaluate_space_alerts(
        state, now=now + timedelta(seconds=10), free_bytes=9 * ledger.GIB
    )
    assert alerts == []
    cleared, alerts = ledger.evaluate_space_alerts(
        again, now=now + timedelta(minutes=2), free_bytes=12 * ledger.GIB
    )
    assert alerts == []
    assert cleared["active"] == []
    _urgent, alerts = ledger.evaluate_space_alerts(
        cleared, now=now + timedelta(minutes=3), free_bytes=4 * ledger.GIB
    )
    assert any("緊急" in message for message in alerts)
    low, alerts = ledger.evaluate_space_alerts(
        {}, now=now + timedelta(minutes=4), free_bytes=9 * ledger.GIB
    )
    assert alerts and "緊急" not in alerts[0]
    urgent, alerts = ledger.evaluate_space_alerts(
        low, now=now + timedelta(minutes=5), free_bytes=4 * ledger.GIB
    )
    assert len(alerts) == 2
    assert "緊急" in alerts[0]
    assert "減少" in alerts[1]
    _same_urgent, alerts = ledger.evaluate_space_alerts(
        urgent, now=now + timedelta(minutes=6), free_bytes=4 * ledger.GIB
    )
    assert alerts == []


def test_rapid_space_drop_is_reported_once_within_an_hour() -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    state, alerts = ledger.evaluate_space_alerts({}, now=now, free_bytes=15 * ledger.GIB)
    assert alerts == []
    state, alerts = ledger.evaluate_space_alerts(
        state, now=now + timedelta(minutes=30), free_bytes=11 * ledger.GIB
    )
    assert any("減少" in message for message in alerts)
    _state, alerts = ledger.evaluate_space_alerts(
        state, now=now + timedelta(minutes=31), free_bytes=11 * ledger.GIB
    )
    assert alerts == []


def test_rapid_space_drop_uses_peak_reading_within_last_hour() -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    state, alerts = ledger.evaluate_space_alerts({}, now=now, free_bytes=15 * ledger.GIB)
    assert alerts == []
    state, alerts = ledger.evaluate_space_alerts(
        state, now=now + timedelta(minutes=20), free_bytes=13 * ledger.GIB
    )
    assert alerts == []
    _state, alerts = ledger.evaluate_space_alerts(
        state, now=now + timedelta(minutes=40), free_bytes=11 * ledger.GIB
    )
    assert any("減少" in message for message in alerts)


def test_no_gh_uses_prior_pr_snapshot_and_page_updates_in_place(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    guard = scratch / "run-guard-20261223" / "task-a"
    guard.mkdir(parents=True)
    (guard / "owner.json").write_text(
        json.dumps(
            {"code": "task-a", "created_at": "2026-12-23T12:00:00+08:00", "branch": "feature/a"}
        ),
        encoding="utf-8",
    )
    (guard / "DONE").write_text(
        json.dumps(
            {
                "code": "task-a",
                "finished_at": "2026-12-23T12:10:00+08:00",
                "outcome": "PARTIAL",
                "reason": "blocked",
                "next_by": "owner",
                "result": str(scratch / "task-output"),
            }
        ),
        encoding="utf-8",
    )
    (scratch / "task-output").mkdir()
    ledger_dir = scratch / "ledger"
    now = datetime(2026, 12, 23, 12, 30, 5, tzinfo=UTC)
    prs = [
        {
            "number": 7,
            "title": "Good PR",
            "url": "https://github.com/example/repo/pull/7",
            "state": "OPEN",
            "isDraft": False,
            "mergeable": "MERGEABLE",
            "reviewDecision": "APPROVED",
            "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}],
            "headRefName": "feature/a",
        }
    ]

    def live(_repo: Path) -> tuple[list[dict[str, object]], None]:
        return cast(list[dict[str, object]], prs), None

    changed, _alerts, _elapsed = ledger.update_page(
        repo_root=repo,
        scratch_root=scratch,
        ledger_dir=ledger_dir,
        now=now,
        pr_fetcher=live,
        free_bytes_reader=lambda _path: 13 * ledger.GIB,
        boot_time_reader=lambda: now - timedelta(minutes=10),
    )
    assert changed
    first_page = (ledger_dir / "README.md").read_text(encoding="utf-8")
    assert "可合併 PR" in first_page and "#7" in first_page
    assert "交由 Owner 的下一步" in first_page
    assert "未填下一步" in first_page
    assert "[task-output](../task-output)" in first_page

    changed, _alerts, _elapsed = ledger.update_page(
        repo_root=repo,
        scratch_root=scratch,
        ledger_dir=ledger_dir,
        now=now + timedelta(seconds=4),
        pr_fetcher=live,
        free_bytes_reader=lambda _path: 13 * ledger.GIB,
        boot_time_reader=lambda: now - timedelta(minutes=10),
    )
    assert not changed

    changed, _alerts, _elapsed = ledger.update_page(
        repo_root=repo,
        scratch_root=scratch,
        ledger_dir=ledger_dir,
        now=now + timedelta(seconds=8),
        pr_fetcher=lambda _repo: (None, "gh missing"),
        free_bytes_reader=lambda _path: 13 * ledger.GIB,
        boot_time_reader=lambda: now - timedelta(minutes=10),
    )
    assert changed
    page = (ledger_dir / "README.md").read_text(encoding="utf-8")
    assert "GitHub PR=沿用快照" in page
    assert "回收盤點=查不到（需要重新盤點）" in page  # noqa: RUF001
    assert "最近刷新失敗；舊快照保留。" not in page  # noqa: RUF001
    assert "沿用快照" in page
    assert "#7" in page
    assert sorted(path.name for path in ledger_dir.iterdir()) == ["README.md", "state.json"]


def test_page_space_sample_is_stable_within_five_minute_bucket(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    scratch.mkdir(parents=True)
    ledger_dir = scratch / "ledger"
    now = datetime(2026, 12, 23, 12, 30, 5, tzinfo=UTC)

    def empty_prs(_repo: Path) -> tuple[list[dict[str, object]], None]:
        return [], None

    def run(at: datetime, free: int) -> tuple[bool, list[str], float]:
        return ledger.update_page(
            repo_root=repo,
            scratch_root=scratch,
            ledger_dir=ledger_dir,
            now=at,
            pr_fetcher=empty_prs,
            free_bytes_reader=lambda _path: free,
            boot_time_reader=lambda: now - timedelta(minutes=10),
        )

    changed, _alerts, _elapsed = run(now, 12 * ledger.GIB)
    assert changed
    changed, _alerts, _elapsed = run(now + timedelta(minutes=2), 20 * ledger.GIB)
    assert not changed
    assert "12.0 GiB" in (ledger_dir / "README.md").read_text(encoding="utf-8")
    changed, _alerts, _elapsed = run(now + timedelta(minutes=5), 20 * ledger.GIB)
    assert changed
    assert "20.0 GiB" in (ledger_dir / "README.md").read_text(encoding="utf-8")


def test_fetch_prs_returns_unavailable_when_gh_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def missing_gh(*_args: object, **_kwargs: object) -> None:
        raise FileNotFoundError("gh not found")

    monkeypatch.setattr(ledger.subprocess, "run", missing_gh)
    prs, error = ledger.fetch_pull_requests(tmp_path)

    assert prs is None
    assert error == "gh not found"


def test_concurrent_later_process_exits_without_touching_page(tmp_path: Path) -> None:
    scratch = tmp_path / "_scratch"
    scratch.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    ledger_dir = scratch / "ledger"
    ledger_dir.mkdir()
    state_path = ledger_dir / "state.json"
    state_path.write_text("{}\n", encoding="utf-8")
    with state_path.open("a+", encoding="utf-8") as holder:
        fcntl.flock(holder.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)

        def forbidden(_repo: Path) -> tuple[list[dict[str, object]] | None, str | None]:
            raise AssertionError("must not run")

        changed, alerts, _elapsed = ledger.update_page(
            repo_root=repo,
            scratch_root=scratch,
            ledger_dir=ledger_dir,
            now=datetime(2026, 12, 24, 12, 0, tzinfo=UTC),
            pr_fetcher=forbidden,
            free_bytes_reader=lambda _path: 20 * ledger.GIB,
            boot_time_reader=lambda: datetime(2026, 12, 24, 11, 50, tzinfo=UTC),
        )
        assert not changed
        assert alerts == []
        assert not (ledger_dir / "README.md").exists()


def test_reclaim_summary_keeps_unknown_private_bytes_unknown(tmp_path: Path) -> None:
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    summary = ledger.summarize_reclaim_plan(
        {
            "status": "COMPLETE",
            "counts": {"SCRATCH_DELETE_NOW": 1},
            "items": [
                {
                    "path": "/scratch/old-run",
                    "category": "SCRATCH_DELETE_NOW",
                    "reason": "older than 7 days",
                    "logical_bytes": 100,
                    "private_bytes": None,
                }
            ],
        },
        observed_at=now,
        plan_path=tmp_path / "plan",
    )
    groups = cast(dict[str, object], summary["groups"])
    clear = cast(dict[str, object], groups["clear"])
    assert clear["count"] == 1
    assert clear["logical_bytes"] == 100
    assert clear["private_bytes"] is None


def test_auto_refreshes_cleanup_after_twenty_hours_and_then_reuses_snapshot(
    tmp_path: Path,
) -> None:
    scratch = tmp_path / "_scratch"
    scratch.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    ledger_dir = scratch / "ledger"
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    old_cleanup: dict[str, object] = {
        "observed_at": (now - timedelta(hours=21)).isoformat(),
        "groups": {},
    }
    ledger_dir.mkdir()
    (ledger_dir / "state.json").write_text(json.dumps({"cleanup": old_cleanup}), encoding="utf-8")
    calls: list[datetime] = []

    def refresh(at: datetime) -> dict[str, object]:
        calls.append(at)
        return {
            "observed_at": at.isoformat(),
            "plan_path": str(tmp_path / "plan"),
            "groups": {},
        }

    def empty_prs(_repo: Path) -> tuple[list[dict[str, object]], None]:
        return [], None

    def free_space(_path: Path) -> int:
        return 20 * ledger.GIB

    def run(at: datetime) -> tuple[bool, list[str], float]:
        return ledger.update_page(
            repo_root=repo,
            scratch_root=scratch,
            ledger_dir=ledger_dir,
            now=at,
            pr_fetcher=empty_prs,
            free_bytes_reader=free_space,
            cleanup_refresh=refresh,
            auto=True,
            boot_time_reader=lambda: now - timedelta(minutes=10),
        )

    run(now)
    assert calls == [now]
    run(now + timedelta(minutes=1))
    assert calls == [now]


def test_auto_refresh_validates_using_elapsed_refresh_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    scratch = tmp_path / "_scratch"
    scratch.mkdir()
    repo = tmp_path / "repo"
    repo.mkdir()
    ledger_dir = scratch / "ledger"
    ledger_dir.mkdir()
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)
    old_cleanup: ledger.JsonObject = {
        "observed_at": (now - timedelta(hours=21)).isoformat(),
        "groups": {},
    }
    (ledger_dir / "state.json").write_text(json.dumps({"cleanup": old_cleanup}), encoding="utf-8")
    observed_validation_times: list[datetime] = []
    monotonic_ticks = iter((100.0, 200.0, 205.0, 210.0))

    class FakeTime:
        @staticmethod
        def monotonic() -> float:
            return next(monotonic_ticks)

    monkeypatch.setattr(ledger, "time", FakeTime)

    def capture_inventory(
        _cleanup: object, _repo: Path, _scratch: Path, validation_now: datetime
    ) -> tuple[
        list[ledger.JsonObject], str, dict[str, ledger.JsonObject], dict[str, int], int | None
    ]:
        observed_validation_times.append(validation_now)
        statuses: dict[str, ledger.JsonObject] = {
            name: {"status": "disabled", "reason": "synthetic"} for name in ledger.LIST_CATEGORIES
        }
        return [], "", statuses, {}, None

    monkeypatch.setattr(ledger, "_load_plan_inventory", capture_inventory)

    def refresh(at: datetime) -> dict[str, object]:
        return {
            "observed_at": (at + timedelta(seconds=4)).isoformat(),
            "plan_path": str(tmp_path / "plan"),
            "groups": {},
        }

    ledger.update_page(
        repo_root=repo,
        scratch_root=scratch,
        ledger_dir=ledger_dir,
        now=now,
        pr_fetcher=lambda _repo: ([], None),
        free_bytes_reader=lambda _path: 20 * ledger.GIB,
        cleanup_refresh=refresh,
        auto=True,
        boot_time_reader=lambda: now - timedelta(minutes=10),
    )

    assert observed_validation_times == [now + timedelta(seconds=5)]


def test_failed_cleanup_refresh_hides_previously_valid_cleanable_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "project"
    scratch = repo / ".task-data" / "_scratch"
    repo.mkdir()
    now = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    observed = now - timedelta(hours=21)
    candidate = scratch / "old-candidate"
    candidate.mkdir(parents=True)
    os.utime(candidate, (observed.timestamp() - 60, observed.timestamp() - 60))
    _scratch, _directory, _plan, cleanup = _write_inventory(
        repo, observed, [_inventory_item(candidate, "SCRATCH_DELETE_NOW")]
    )
    guard = scratch / "run-guard-20261224" / "task-a"
    guard.mkdir(parents=True)
    (guard / "owner.json").write_text(
        json.dumps(
            {"code": "task-a", "created_at": now.isoformat(), "output_root_path": str(candidate)}
        ),
        encoding="utf-8",
    )
    (guard / "DONE").write_text(
        json.dumps(
            {
                "code": "task-a",
                "finished_at": now.isoformat(),
                "outcome": "COMPLETED",
                "result": str(candidate),
            }
        ),
        encoding="utf-8",
    )
    ledger_dir = scratch / "ledger"
    ledger_dir.mkdir()
    state_path = ledger_dir / "state.json"
    state_path.write_text(json.dumps({"cleanup": cleanup}), encoding="utf-8")
    monkeypatch.setattr(ledger, "_main_lag", _zero_main_lag)

    def failed_refresh(_at: datetime) -> dict[str, object]:
        raise RuntimeError("synthetic refresh failure")

    def empty_prs(_repo: Path) -> tuple[list[dict[str, object]], None]:
        return [], None

    ledger.update_page(
        repo_root=repo,
        scratch_root=scratch,
        ledger_dir=ledger_dir,
        now=now,
        pr_fetcher=empty_prs,
        free_bytes_reader=lambda _path: 20 * ledger.GIB,
        cleanup_refresh=failed_refresh,
        auto=True,
        boot_time_reader=lambda: now - timedelta(minutes=10),
    )

    page = (ledger_dir / "README.md").read_text(encoding="utf-8")
    cleanable_section = page.split("**可清理清單**", 1)[1].split("**任務資源**", 1)[0]
    state = json.loads(state_path.read_text(encoding="utf-8"))
    assert "最近刷新失敗；舊快照保留。待刷新（超過 20 小時）" in page  # noqa: RUF001
    assert "回收盤點更新失敗，暫停列出候選與預覽指令。" in cleanable_section  # noqa: RUF001
    assert "查不到；不判定可清。" in cleanable_section  # noqa: RUF001
    assert str(candidate) not in cleanable_section
    assert "--execute" not in cleanable_section
    assert state["cleanup"] == cleanup
    assert state["refresh_failed"] is True
    assert state["plan_issue"] == ""
    resource_rows = state["digest"]["resources"]
    candidate_rows = [row for row in resource_rows if row["path"] == str(candidate)]
    assert len(candidate_rows) == 1
    assert candidate_rows[0]["status"] == "HOLD"
    assert not any(row["status"] == "PREVIEW_ONLY" for row in resource_rows)
    active_alert_keys = state["digest"]["state"]["active_alert_keys"]
    assert not any(str(candidate) in key and ":PREVIEW_ONLY:" in key for key in active_alert_keys)


def test_page_stays_under_line_limit_and_reports_omitted_chains(tmp_path: Path) -> None:
    records = [
        {
            "code": f"task-{index}",
            "target": f"target {index}",
            "status": "進行中",
            "next_step": "查不到",
            "chain_size": 1,
            "last_activity": "2026-12-23T12:00:00+08:00",
        }
        for index in range(200)
    ]
    now = datetime(2026, 12, 23, 12, 0, tzinfo=UTC)

    page = ledger.render_page(
        now=now,
        free_bytes=20 * ledger.GIB,
        records=cast(list[dict[str, object]], records),
        task_count=200,
        legacy_no_done_count=0,
        scan_issues=[],
        prs=[],
        pr_snapshot_at=None,
        pr_stale=False,
        cleanup=None,
        repo_root=tmp_path,
        ledger_dir=tmp_path / "_scratch" / "ledger",
    )

    assert len(page.splitlines()) <= 150
    assert "另有 170 筆" in page
    assert "20.0 GiB" in page


def test_page_lists_existing_large_clear_candidates_from_full_task_chain(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    scratch = repo / ".task-data" / "_scratch"
    output_root = scratch / "large-output"
    output_root.mkdir(parents=True)
    large_file = output_root / "kept-for-ledger.bin"
    with large_file.open("wb") as stream:
        stream.truncate(100 * 1024**2)
    records = [
        _task(
            "large-parent",
            created_at="2026-12-22T12:00:00+08:00",
            done={
                "code": "large-parent",
                "finished_at": "2026-12-22T12:10:00+08:00",
                "large_files": [
                    {
                        "relative_path": "kept-for-ledger.bin",
                        "bytes": 100 * 1024**2,
                        "classification": "CLEAR_CANDIDATE",
                        "keep_reason": None,
                    },
                    {
                        "relative_path": "removed.bin",
                        "bytes": 100 * 1024**2,
                        "classification": "CLEAR_CANDIDATE",
                        "keep_reason": None,
                    },
                    {
                        "relative_path": "retained.bin",
                        "bytes": 100 * 1024**2,
                        "classification": "RETAINED",
                        "keep_reason": "needed for comparison",
                    },
                ],
            },
            owner_fields={"output_root_path": str(output_root)},
        ),
        _task(
            "large-child",
            created_at="2026-12-23T12:00:00+08:00",
            continued_from="large-parent",
            owner_fields={"output_root_path": str(scratch / "child-output")},
        ),
    ]
    chains = ledger.build_chains(records)

    page = ledger.render_page(
        now=datetime(2026, 12, 23, 12, 0, tzinfo=UTC),
        free_bytes=20 * ledger.GIB,
        records=chains,
        task_count=2,
        legacy_no_done_count=0,
        scan_issues=[],
        prs=[],
        pr_snapshot_at=None,
        pr_stale=False,
        cleanup=None,
        repo_root=repo,
        ledger_dir=scratch / "ledger",
    )

    assert str(large_file) in page
    assert "msa_delete.py" in page
    assert "實際釋放量以 msa_delete 預覽為準" in page
    assert "removed.bin" not in page
    assert "retained.bin" not in page
