from __future__ import annotations

import fcntl
import hashlib
import io
import json
import mmap
import os
import plistlib
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from pathlib import Path
from typing import cast
from zoneinfo import ZoneInfo

import pytest
from tests.msa_tool_version_support import stub_official_tool_version
from tools import msa_delete

from lottolab.interfaces.api import research_backtests
from lottolab.interfaces.cli import replay_backfill

# Traditional Chinese output assertions intentionally use full-width punctuation.
# ruff: noqa: RUF001

_HOLDER_TEST_NOW = datetime(2026, 12, 18, 4, 0, tzinfo=UTC)


class _FrozenHolderDateTime(datetime):
    @classmethod
    def now(cls, tz: tzinfo | None = None) -> _FrozenHolderDateTime:
        return cls.fromtimestamp(_HOLDER_TEST_NOW.timestamp(), tz=tz)


def _new_call_log() -> list[list[str]]:
    return []


@pytest.fixture(autouse=True)
def isolate_git_config(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    stub_official_tool_version(monkeypatch, msa_delete)


@dataclass
class FakeExternalCommands:
    gh_rows: list[dict[str, str]] | None = None
    gh_error: str | None = None
    crontab_text: str = ""
    crontab_error: str | None = None
    getconf_temp_directory: str | None = None
    getconf_error: str | None = None
    lsof_stdout: str = ""
    lsof_stderr: str = ""
    lsof_returncode: int = 1
    calls: list[list[str]] = field(default_factory=_new_call_log)

    def run(self, argv: list[str], *, cwd: Path | None = None, timeout: int = 30):
        self.calls.append(argv)
        if argv == ["getconf", "DARWIN_USER_TEMP_DIR"] and self.getconf_temp_directory:
            if self.getconf_error:
                return subprocess.CompletedProcess(argv, 1, "", self.getconf_error)
            return subprocess.CompletedProcess(argv, 0, f"{self.getconf_temp_directory}\n", "")
        if Path(argv[0]).name == "lsof":
            return subprocess.CompletedProcess(
                argv,
                self.lsof_returncode,
                self.lsof_stdout,
                self.lsof_stderr,
            )
        if argv[0] == "gh":
            if self.gh_error:
                return subprocess.CompletedProcess(argv, 1, "", self.gh_error)
            return subprocess.CompletedProcess(argv, 0, json.dumps(self.gh_rows or []), "")
        if argv[0] == "crontab":
            if self.crontab_error:
                return subprocess.CompletedProcess(argv, 1, "", self.crontab_error)
            return subprocess.CompletedProcess(argv, 0, self.crontab_text, "")
        return subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout,
        )


@dataclass
class Context:
    repo: Path
    home: Path
    trash: Path
    log_root: Path
    protected_file: Path
    external: FakeExternalCommands
    main_checkout: Path | None = None

    def runtime(self) -> msa_delete.Runtime:
        return msa_delete.Runtime(
            repo=self.repo,
            protected_file=self.protected_file,
            home=self.home,
            trash=self.trash,
            log_root=self.log_root,
            main_checkout=self.main_checkout or self.repo,
            command_runner=self.external.run,
        )

    def manager(self) -> msa_delete.DeleteManager:
        return msa_delete.DeleteManager(self.runtime())


class FakeInput(io.StringIO):
    def __init__(self, text: str, *, interactive: bool):
        super().__init__(text)
        self.interactive = interactive

    def isatty(self) -> bool:
        return self.interactive


def _git(cwd: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip()


def _context(
    tmp_path: Path,
    *,
    product_source: str = "# synthetic product\n",
    main_checkout: Path | None = None,
) -> Context:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "--initial-branch=main")
    _git(repo, "config", "user.name", "MSA G2 test")
    _git(repo, "config", "user.email", "msa-g2-test@example.invalid")
    (repo / "src/lottolab").mkdir(parents=True)
    (repo / "tools").mkdir()
    (repo / "src/lottolab/product.py").write_text(product_source, encoding="utf-8")
    (repo / "tools/fake_tool.py").write_text("# synthetic tool\n", encoding="utf-8")
    (repo / "tools/msa_delete.py").write_text(
        "from tools import msa_scratch_clone_guard\n", encoding="utf-8"
    )
    (repo / "tools/msa_main_freshness.py").write_text(
        "# synthetic freshness check\n", encoding="utf-8"
    )
    (repo / "tools/msa_scratch_clone_guard.py").write_text(
        "# synthetic clone guard\n", encoding="utf-8"
    )
    protected_file = repo / "tools/protected_paths.txt"
    protected_file.write_text("# synthetic fixed paths\n", encoding="utf-8")
    (repo / "README.md").write_text("base\n", encoding="utf-8")

    remote = tmp_path / "origin.git"
    remote.mkdir()
    _git(remote, "init", "--bare", "--initial-branch=main")
    _git(repo, "add", "-f", ".")
    _git(repo, "commit", "-m", "synthetic base")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "--set-upstream", "origin", "main")

    home = tmp_path / "home"
    home.mkdir()
    return Context(
        repo=repo,
        home=home,
        trash=tmp_path / "trash",
        log_root=tmp_path / "log",
        protected_file=protected_file,
        external=FakeExternalCommands(),
        main_checkout=main_checkout,
    )


def _write_fixed_path(context: Context, path: Path) -> None:
    context.protected_file.write_text(f"# test source\n{path}\n", encoding="utf-8")


def _ignore_worktree_paths(worktree: Path, *patterns: str) -> None:
    exclude_file = Path(
        _git(
            worktree,
            "rev-parse",
            "--path-format=absolute",
            "--git-path",
            "info/exclude",
        )
    )
    existing = exclude_file.read_text(encoding="utf-8") if exclude_file.exists() else ""
    separator = "" if not existing or existing.endswith("\n") else "\n"
    exclude_file.write_text(f"{existing}{separator}{'\n'.join(patterns)}\n", encoding="utf-8")


def _new_pushed_worktree(context: Context, path: Path, branch: str = "pushed-clean") -> Path:
    _git(context.repo, "worktree", "add", "-b", branch, str(path), "main")
    (path / "pushed.txt").write_text("pushed\n", encoding="utf-8")
    _git(path, "add", "pushed.txt")
    _git(path, "commit", "-m", "pushed branch commit")
    _git(path, "push", "--set-upstream", "origin", branch)
    return path


def _set_mtime(path: Path, timestamp_ns: int) -> None:
    os.utime(path, ns=(timestamp_ns, timestamp_ns))


def _age_pushed_worktree(context: Context, worktree: Path) -> None:
    old_ns = time.time_ns() - 3 * 24 * 60 * 60 * 1_000_000_000
    old_seconds = old_ns // 1_000_000_000
    environment = {
        **os.environ,
        "GIT_AUTHOR_DATE": f"@{old_seconds}",
        "GIT_COMMITTER_DATE": f"@{old_seconds}",
    }
    amended = subprocess.run(
        ["git", "commit", "--amend", "--no-edit", f"--date=@{old_seconds}"],
        cwd=worktree,
        env=environment,
        capture_output=True,
        text=True,
        check=False,
    )
    assert amended.returncode == 0, amended.stderr
    branch = _git(worktree, "branch", "--show-current")
    _git(worktree, "push", "--force", "origin", f"HEAD:refs/heads/{branch}")

    for current, directories, filenames in os.walk(worktree):
        directories[:] = [name for name in directories if name != ".git"]
        for filename in filenames:
            if filename != ".git":
                _set_mtime(Path(current) / filename, old_ns)
    gitdir = Path(
        _git(
            worktree,
            "rev-parse",
            "--path-format=absolute",
            "--git-dir",
        )
    )
    for relative in ("HEAD", "logs/HEAD", "index"):
        metadata = gitdir / relative
        if metadata.exists():
            _set_mtime(metadata, old_ns)


def _age_recency_inputs(worktree: Path, now_ns: int) -> tuple[Path, Path]:
    old_ns = now_ns - 3 * 24 * 60 * 60 * 1_000_000_000
    for current, directories, filenames in os.walk(worktree):
        directories[:] = [name for name in directories if name != ".git"]
        for filename in filenames:
            if filename != ".git":
                _set_mtime(Path(current) / filename, old_ns)
    gitdir = Path(
        _git(
            worktree,
            "rev-parse",
            "--path-format=absolute",
            "--git-dir",
        )
    )
    head_path = gitdir / "HEAD"
    logs_head_path = gitdir / "logs/HEAD"
    _set_mtime(head_path, old_ns)
    if logs_head_path.exists():
        _set_mtime(logs_head_path, old_ns)
    return head_path, logs_head_path


def _write_codex_session(
    context: Context,
    *,
    cwd: Path,
    now_ns: int,
    mtime_ns: int | None = None,
    mentioned_path: Path | None = None,
) -> Path:
    session = context.home / ".codex/sessions/nested/rollout-test.jsonl"
    session.parent.mkdir(parents=True, exist_ok=True)
    records = [json.dumps({"payload": {"cwd": str(cwd)}})]
    if mentioned_path is not None:
        records.append(json.dumps({"message": f"Path {mentioned_path}"}))
    session.write_text("\n".join(records) + "\n", encoding="utf-8")
    _set_mtime(session, mtime_ns or now_ns - 60 * 60 * 1_000_000_000)
    return session


def _write_claude_session(context: Context, *, records: list[dict[str, str]], now_ns: int) -> Path:
    session = context.home / ".claude/projects/project/session.jsonl"
    session.parent.mkdir(parents=True, exist_ok=True)
    session.write_text("".join(json.dumps(record) + "\n" for record in records), encoding="utf-8")
    _set_mtime(session, now_ns - 60 * 60 * 1_000_000_000)
    return session


def _log_records(context: Context) -> list[dict[str, object]]:
    log_path = context.log_root / msa_delete.LOG_FILE_NAME
    return [json.loads(line) for line in log_path.read_text(encoding="utf-8").splitlines()]


def _write_delete_holder(
    context: Context,
    clone: Path,
    *,
    holder: str,
    released: bool = False,
) -> Path:
    clone.parent.mkdir(parents=True, exist_ok=True)
    clone.write_bytes(b"synthetic sqlite clone")
    record: dict[str, object] = {
        "holder": holder,
        "created_at": _HOLDER_TEST_NOW.isoformat(),
        "source_path": str(context.repo / "source.sqlite3"),
        "pid": 2_000_000_000,
        "source_change_counter": 1,
        "source_page_count": 1,
        "source_size_bytes": 1,
    }
    if released:
        record["released_at"] = _HOLDER_TEST_NOW.isoformat()
    sidecar = Path(f"{clone}.holder.json")
    sidecar.write_text(json.dumps(record), encoding="utf-8")
    return sidecar


def _write_run_guard(context: Context, holder: str) -> Path:
    scratch = context.repo / ".task-data" / "_scratch"
    run_day = _HOLDER_TEST_NOW.astimezone(ZoneInfo("Asia/Taipei"))
    guard_directory = scratch / f"run-guard-{run_day:%Y%m%d}" / holder
    guard_directory.mkdir(parents=True)
    (guard_directory / "owner.json").write_text(json.dumps({"code": holder}), encoding="utf-8")
    return guard_directory


def _freeze_holder_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(msa_delete.msa_scratch_clone_guard, "datetime", _FrozenHolderDateTime)


def test_default_preview_reports_size_and_reason_without_changing_target(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target = tmp_path / "ordinary.txt"
    target.write_bytes(b"safe")
    output = io.StringIO()

    status = context.manager().run(str(target), stdout=output)

    assert status == 0
    assert target.read_bytes() == b"safe"
    assert not context.trash.exists()
    assert "大小：4 B" in output.getvalue()
    assert "安全判斷：允許" in output.getvalue()
    assert "預覽，尚未改動目標" in output.getvalue()
    records = _log_records(context)
    assert len(records) == 1
    assert records[0]["target"] == str(target)
    assert records[0]["result"] == "PREVIEW_ONLY"
    assert "timestamp" in records[0]


@pytest.mark.parametrize("target_kind", ["clone", "holder", "journal", "directory"])
def test_delete_blocks_active_apfs_holder_for_all_related_targets(
    tmp_path: Path, target_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze_holder_clock(monkeypatch)
    context = _context(tmp_path)
    holder = "active-clone-task"
    if target_kind == "directory":
        container = tmp_path / "container"
        clone = container / "database.sqlite3"
    else:
        container = tmp_path
        clone = tmp_path / "database.sqlite3"
    sidecar = _write_delete_holder(context, clone, holder=holder)
    _write_run_guard(context, holder)

    if target_kind == "clone":
        target = clone
    elif target_kind == "holder":
        target = sidecar
    elif target_kind == "journal":
        target = Path(f"{clone}-journal")
        target.write_text("journal", encoding="utf-8")
    else:
        target = container

    decision = context.manager().evaluate(str(target))

    assert not decision.allowed
    assert f"holder={holder}" in decision.reason
    assert "run-guard" in decision.reason


def test_delete_blocks_clone_with_active_space_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _freeze_holder_clock(monkeypatch)
    context = _context(tmp_path)
    holder = "space-lease-task"
    clone = tmp_path / "leased.sqlite3"
    _write_delete_holder(context, clone, holder=holder)
    now = _HOLDER_TEST_NOW
    lease_root = context.repo / ".task-data" / "_scratch" / "space-leases"
    lease_root.mkdir(parents=True)
    (lease_root / f"{holder}.json").write_text(
        json.dumps(
            {
                "code": holder,
                "need_gib": 1,
                "pid": None,
                "created_at": now.isoformat(),
                "expires_at": (now + timedelta(hours=1)).isoformat(),
                "paths": [],
            }
        ),
        encoding="utf-8",
    )

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed
    assert f"holder={holder}" in decision.reason
    assert f"lease={holder}" in decision.reason


def test_delete_allows_released_holder_to_continue_through_other_checks(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    clone = tmp_path / "released.sqlite3"
    _write_delete_holder(context, clone, holder="released-task", released=True)

    decision = context.manager().evaluate(str(clone))

    assert decision.allowed


def test_delete_fails_closed_for_corrupt_holder_json(tmp_path: Path) -> None:
    context = _context(tmp_path)
    clone = tmp_path / "corrupt.sqlite3"
    clone.write_text("clone", encoding="utf-8")
    sidecar = Path(f"{clone}.holder.json")
    sidecar.write_text("{corrupt", encoding="utf-8")

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed
    assert "fail closed" in decision.reason
    assert "holder record cannot be read" in decision.reason


def test_ordinary_file_inside_main_checkout_ignores_unrelated_dirty_status(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    target = context.repo / "ordinary-inside-checkout.txt"
    target.write_text("safe", encoding="utf-8")

    decision = context.manager().evaluate(str(target))

    assert decision.allowed
    assert decision.action == "trash_file"


def test_execute_is_rejected_without_interactive_stdin(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target = tmp_path / "keep.txt"
    target.write_text("keep", encoding="utf-8")
    output = io.StringIO()

    status = msa_delete.main(
        ["--execute", str(target)],
        runtime=context.runtime(),
        stdin=FakeInput("y\n", interactive=False),
        stdout=output,
    )

    assert status == 1
    assert target.read_text(encoding="utf-8") == "keep"
    assert not context.trash.exists()
    assert "stdin 不是互動終端" in output.getvalue()
    assert _log_records(context)[0]["result"] == "BLOCKED"


def test_fixed_protection_blocks_exact_target_and_ancestor(tmp_path: Path) -> None:
    context = _context(tmp_path)
    protected_dir = tmp_path / "protected"
    protected_dir.mkdir()
    protected_file = protected_dir / "keep.db"
    protected_file.write_text("keep", encoding="utf-8")
    _write_fixed_path(context, protected_file)

    exact = context.manager().evaluate(str(protected_file))
    ancestor = context.manager().evaluate(str(protected_dir))

    assert not exact.allowed
    assert not ancestor.allowed
    assert "tools/protected_paths.txt" in exact.reason
    assert "tools/protected_paths.txt" in ancestor.reason

    protected_tree = tmp_path / "protected-tree"
    child = protected_tree / "nested" / "child.bin"
    child.parent.mkdir(parents=True)
    child.write_bytes(b"child")
    context.protected_file.write_text(f"{protected_file}\n{protected_tree}\n", encoding="utf-8")
    descendant = context.manager().evaluate(str(child))
    assert not descendant.allowed
    assert "tools/protected_paths.txt" in descendant.reason


def test_protected_launchagent_path_and_plist_are_blocked(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target = tmp_path / "Application Support" / "scheduled-input.db"
    target.parent.mkdir()
    target.write_text("live", encoding="utf-8")
    launch_agents = context.home / "Library/LaunchAgents"
    launch_agents.mkdir(parents=True)
    plist_path = launch_agents / "synthetic.plist"
    plist_path.write_bytes(
        plistlib.dumps(
            {
                "Label": "com.example.synthetic",
                "ProgramArguments": ["/usr/bin/python", str(target)],
            }
        )
    )

    referenced = context.manager().evaluate(str(target))
    plist = context.manager().evaluate(str(plist_path))
    label = context.manager().evaluate("com.example.synthetic")

    assert not referenced.allowed
    assert "LaunchAgent plist" in referenced.reason
    assert not plist.allowed
    assert "LaunchAgent plist" in plist.reason
    assert not label.allowed
    assert "launchd label 受保護" in label.reason


def test_crontab_path_reference_is_blocked(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target = tmp_path / "cron support" / "nightly-input.csv"
    target.parent.mkdir()
    target.write_text("live", encoding="utf-8")
    context.external.crontab_text = f'*/5 * * * * /usr/bin/python "{target}"\n'

    decision = context.manager().evaluate(str(target))

    assert not decision.allowed
    assert "crontab line 1" in decision.reason


def test_origin_main_product_reference_is_blocked(tmp_path: Path) -> None:
    target = tmp_path / "origin-product-input.txt"
    target.write_text("live", encoding="utf-8")
    context = _context(tmp_path, product_source=f'PRODUCT_INPUT = "{target}"\n')

    decision = context.manager().evaluate(str(target))

    assert not decision.allowed
    assert "origin/main" in decision.reason


def test_dynamic_container_references_allow_unprotected_children(tmp_path: Path) -> None:
    main_checkout = (tmp_path / "main-checkout").resolve()
    task_data = main_checkout / ".task-data"
    worktrees = main_checkout / ".worktrees"
    context = _context(
        tmp_path,
        product_source=(
            f'CONTAINERS = ["{tmp_path}", "{main_checkout}", "{task_data}", "{worktrees}"]\n'
        ),
        main_checkout=main_checkout,
    )

    task_data.mkdir(parents=True)
    worktrees.mkdir(parents=True)
    scratch_target = task_data / "_scratch" / "candidate.txt"
    scratch_target.parent.mkdir(parents=True)
    scratch_target.write_text("preview", encoding="utf-8")
    worktree_child = worktrees / "candidate.txt"
    worktree_child.write_text("preview", encoding="utf-8")

    scratch_decision = context.manager().evaluate(str(scratch_target))
    worktree_child_decision = context.manager().evaluate(str(worktree_child))
    task_data_decision = context.manager().evaluate(str(task_data))
    worktrees_decision = context.manager().evaluate(str(worktrees))
    main_checkout_decision = context.manager().evaluate(str(main_checkout))

    assert scratch_decision.allowed
    assert worktree_child_decision.allowed
    assert not task_data_decision.allowed
    assert not worktrees_decision.allowed
    assert not main_checkout_decision.allowed
    assert "目標與保護項重疊" in task_data_decision.reason
    assert "目標與保護項重疊" in worktrees_decision.reason
    assert str(task_data) in task_data_decision.reason
    assert "主 checkout" in main_checkout_decision.reason


def test_scratch_root_reference_allows_task_folders_below_it(tmp_path: Path) -> None:
    main_checkout = (tmp_path / "main-checkout").resolve()
    scratch_root = main_checkout / ".task-data" / "_scratch"
    task_folder = scratch_root / "old-task"
    task_folder.mkdir(parents=True)
    rows = task_folder / "rows.csv"
    rows.write_text("preview", encoding="utf-8")
    old_ns = time.time_ns() - 3 * 24 * 60 * 60 * 1_000_000_000
    _set_mtime(rows, old_ns)
    _set_mtime(task_folder, old_ns)
    context = _context(
        tmp_path,
        product_source=f'SCRATCH = Path("{scratch_root}")\n',
        main_checkout=main_checkout,
    )

    task_decision = context.manager().evaluate(str(task_folder))
    root_decision = context.manager().evaluate(str(scratch_root))

    assert task_decision.allowed, task_decision.reason
    assert not root_decision.allowed
    assert "目標與保護項重疊" in root_decision.reason
    assert str(scratch_root) in root_decision.reason


def test_scratch_folder_outside_main_checkout_still_blocks_children(tmp_path: Path) -> None:
    main_checkout = (tmp_path / "main-checkout").resolve()
    main_checkout.mkdir()
    other_scratch = (tmp_path / "other-project").resolve() / ".task-data" / "_scratch"
    kept = other_scratch / "kept"
    kept.mkdir(parents=True)
    context = _context(
        tmp_path,
        product_source=f'OTHER_SCRATCH = Path("{other_scratch}")\n',
        main_checkout=main_checkout,
    )

    decision = context.manager().evaluate(str(kept))

    assert not decision.allowed
    assert "目標與保護項重疊" in decision.reason
    assert str(other_scratch) in decision.reason


def test_external_worktree_container_allows_child_worktrees_through_alias(
    tmp_path: Path,
) -> None:
    main_checkout = tmp_path / "MathStatisticalAnalysis"
    main_checkout.mkdir()
    external_container = main_checkout.parent / ".worktrees" / main_checkout.name
    external_container.mkdir(parents=True)
    container_alias = tmp_path / "external-worktrees"
    container_alias.symlink_to(external_container, target_is_directory=True)
    old_worktree = external_container / "old-worktree"
    old_worktree.mkdir()
    context = _context(
        tmp_path,
        product_source=f'WORKTREE_ROOT = "{container_alias}"\n',
        main_checkout=main_checkout,
    )

    decision = context.manager().evaluate(str(old_worktree))

    assert decision.allowed
    assert "目標與保護項重疊" not in decision.reason


def test_external_worktree_container_and_parent_are_blocked(tmp_path: Path) -> None:
    main_checkout = tmp_path / "MathStatisticalAnalysis"
    main_checkout.mkdir()
    external_container = main_checkout.parent / ".worktrees" / main_checkout.name
    external_container.mkdir(parents=True)
    context = _context(
        tmp_path,
        product_source=f'WORKTREE_ROOT = "{external_container}"\n',
        main_checkout=main_checkout,
    )

    container_decision = context.manager().evaluate(str(external_container))
    parent_decision = context.manager().evaluate(str(external_container.parent))

    assert not container_decision.allowed
    assert not parent_decision.allowed
    assert "目標與保護項重疊" in container_decision.reason
    assert "目標與保護項重疊" in parent_decision.reason


def test_exact_fixed_path_still_blocks_external_worktree(tmp_path: Path) -> None:
    main_checkout = tmp_path / "MathStatisticalAnalysis"
    main_checkout.mkdir()
    external_container = main_checkout.parent / ".worktrees" / main_checkout.name
    scheduled_worktree = external_container / "scheduled-worktree"
    scheduled_worktree.mkdir(parents=True)
    context = _context(
        tmp_path,
        product_source=f'WORKTREE_ROOT = "{external_container}"\n',
        main_checkout=main_checkout,
    )
    _write_fixed_path(context, scheduled_worktree)

    decision = context.manager().evaluate(str(scheduled_worktree))

    assert not decision.allowed
    assert "tools/protected_paths.txt" in decision.reason


def test_other_non_container_product_reference_still_blocks_overlap(
    tmp_path: Path,
) -> None:
    main_checkout = tmp_path / "MathStatisticalAnalysis"
    main_checkout.mkdir()
    protected_worktree = tmp_path / ".worktrees" / "other-project"
    protected_worktree.mkdir(parents=True)
    descendant = protected_worktree / "child.txt"
    descendant.write_text("protected", encoding="utf-8")
    context = _context(
        tmp_path,
        product_source=f'PROTECTED_WORKTREE = "{protected_worktree}"\n',
        main_checkout=main_checkout,
    )

    descendant_decision = context.manager().evaluate(str(descendant))
    ancestor_decision = context.manager().evaluate(str(protected_worktree.parent))

    assert not descendant_decision.allowed
    assert not ancestor_decision.allowed
    assert "目標與保護項重疊" in descendant_decision.reason
    assert "目標與保護項重疊" in ancestor_decision.reason


def test_concrete_dynamic_references_still_block_descendants_and_ancestors(
    tmp_path: Path,
) -> None:
    main_checkout = (tmp_path / "main-checkout").resolve()
    concrete_reference = main_checkout / ".task-data" / "20261102" / "packet.md"
    context = _context(
        tmp_path,
        product_source=f'CONCRETE = "{concrete_reference}"\n',
        main_checkout=main_checkout,
    )
    concrete_reference.parent.mkdir(parents=True)
    concrete_reference.write_text("protected", encoding="utf-8")

    exact = context.manager().evaluate(str(concrete_reference))
    ancestor = context.manager().evaluate(str(concrete_reference.parent))

    assert not exact.allowed
    assert not ancestor.allowed
    assert "origin/main" in exact.reason
    assert "origin/main" in ancestor.reason


def test_blocked_target_is_rejected_before_size_measurement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    target = tmp_path / "protected-before-size.txt"
    target.write_text("keep", encoding="utf-8")
    _write_fixed_path(context, target)

    def fail_if_measured(_: Path) -> tuple[int | None, str | None]:
        raise AssertionError("a blocked target must not be measured")

    monkeypatch.setattr(msa_delete, "_measure_size", fail_if_measured)

    decision = context.manager().evaluate(str(target))

    assert not decision.allowed
    assert "tools/protected_paths.txt" in decision.reason
    assert decision.size_bytes is None


def test_current_worktree_product_reference_is_blocked_including_untracked_file(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    target = tmp_path / "working-tree-input.txt"
    target.write_text("live", encoding="utf-8")
    current_program = context.repo / "src/lottolab/untracked_reference.py"
    current_program.write_text(f'PRODUCT_INPUT = "{target}"\n', encoding="utf-8")

    decision = context.manager().evaluate(str(target))

    assert not decision.allowed
    assert "目前工作樹" in decision.reason


def test_protection_scan_keeps_long_timeout_through_run_wrapper_without_timeout_kw(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    observed_timeouts: list[int] = []
    original_external_run = context.external.run

    def observe_timeout(
        argv: list[str], *, cwd: Path | None = None, timeout: int = 30
    ) -> subprocess.CompletedProcess[str]:
        observed_timeouts.append(timeout)
        return original_external_run(argv, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(context.external, "run", observe_timeout)
    original_run = msa_delete.DeleteManager._run  # pyright: ignore[reportPrivateUsage]

    def wrapped_run(
        manager: msa_delete.DeleteManager,
        argv: list[str],
        *,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        return original_run(manager, argv, cwd=cwd)

    monkeypatch.setattr(msa_delete.DeleteManager, "_run", wrapped_run)
    manager = context.manager()

    assert manager._worktree_list().returncode == 0  # pyright: ignore[reportPrivateUsage]
    assert observed_timeouts == [msa_delete.PROTECTION_SCAN_TIMEOUT_SECONDS]


@pytest.mark.parametrize("scan_kind", ["product", "worktree_list"])
def test_protection_scan_retries_once_after_io_timeout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scan_kind: str,
) -> None:
    context = _context(tmp_path)
    original_run = context.external.run
    scan_timeouts: list[int] = []

    def timeout_then_succeed(
        argv: list[str], *, cwd: Path | None = None, timeout: int = 30
    ) -> subprocess.CompletedProcess[str]:
        is_product_scan = "grep" in argv and "--no-index" not in argv
        is_worktree_list = "worktree" in argv and "list" in argv
        is_target_scan = is_product_scan if scan_kind == "product" else is_worktree_list
        if is_target_scan:
            scan_timeouts.append(timeout)
            if len(scan_timeouts) == 1:
                return subprocess.CompletedProcess(
                    argv,
                    msa_delete.COMMAND_TIMEOUT_RETURN_CODE,
                    "",
                    "synthetic timeout",
                )
        return original_run(argv, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(context.external, "run", timeout_then_succeed)
    manager = context.manager()
    if scan_kind == "product":
        manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]
    else:
        assert manager._worktree_list().returncode == 0  # pyright: ignore[reportPrivateUsage]

    assert scan_timeouts == [msa_delete.PROTECTION_SCAN_TIMEOUT_SECONDS] * 2


@pytest.mark.parametrize("scan_kind", ["product", "worktree_list"])
def test_two_protection_scan_timeouts_keep_target_blocked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    scan_kind: str,
) -> None:
    context = _context(tmp_path)
    target = tmp_path / "timeout-protected-scan-target"
    target.write_text("keep", encoding="utf-8")
    original_run = context.external.run
    scan_timeouts: list[int] = []

    def always_timeout(
        argv: list[str], *, cwd: Path | None = None, timeout: int = 30
    ) -> subprocess.CompletedProcess[str]:
        is_product_scan = "grep" in argv and "--no-index" not in argv
        is_worktree_list = "worktree" in argv and "list" in argv
        is_target_scan = is_product_scan if scan_kind == "product" else is_worktree_list
        if is_target_scan:
            scan_timeouts.append(timeout)
            return subprocess.CompletedProcess(
                argv, msa_delete.COMMAND_TIMEOUT_RETURN_CODE, "", "synthetic timeout"
            )
        return original_run(argv, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(context.external, "run", always_timeout)

    decision = context.manager().evaluate(str(target))

    assert not decision.allowed
    assert "I/O 逾時，可稍後重跑" in decision.reason
    assert scan_timeouts == [msa_delete.PROTECTION_SCAN_TIMEOUT_SECONDS] * 2


def test_origin_commit_cache_rescans_on_new_commit_but_not_same_commit(
    tmp_path: Path,
) -> None:
    first_reference = tmp_path / "origin-first"
    second_reference = tmp_path / "origin-second"
    context = _context(tmp_path, product_source=f'PRODUCT_PATH = "{first_reference}"\n')
    manager = context.manager()

    first = manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]
    same_commit = manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]
    assert same_commit == first
    assert sum("grep" in call for call in context.external.calls) == 1

    source = context.repo / "src/lottolab/product.py"
    source.write_text(f'PRODUCT_PATH = "{second_reference}"\n', encoding="utf-8")
    _git(context.repo, "add", "src/lottolab/product.py")
    _git(context.repo, "commit", "-m", "change origin product reference")
    _git(context.repo, "update-ref", "refs/remotes/origin/main", "HEAD")

    changed_commit = manager._product_references("origin/main")  # pyright: ignore[reportPrivateUsage]

    assert first[0].path == first_reference
    assert changed_commit[0].path == second_reference
    assert sum("grep" in call for call in context.external.calls) == 2


def test_worktree_mmap_content_change_is_scanned_without_metadata_key_reuse(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path, product_source="p='/alpha'\n")
    manager = context.manager()
    source = context.repo / "src/lottolab/product.py"

    with source.open("r+b") as stream, mmap.mmap(stream.fileno(), 0) as mapping:
        mapping[4:5] = b"b"
        first = manager._product_references(None)  # pyright: ignore[reportPrivateUsage]
        stat_before = source.stat()
        mapping[4:5] = b"c"
        stat_after = source.stat()
        second = manager._product_references(None)  # pyright: ignore[reportPrivateUsage]

    assert (stat_before.st_size, stat_before.st_mtime_ns, stat_before.st_ctime_ns) == (
        stat_after.st_size,
        stat_after.st_mtime_ns,
        stat_after.st_ctime_ns,
    )
    assert Path("/blpha") in {item.path for item in first}
    assert Path("/clpha") in {item.path for item in second}
    worktree_greps = [
        call for call in context.external.calls if "grep" in call and "--no-index" in call
    ]
    assert len(worktree_greps) == 2


def test_quoted_product_reference_preserves_paths_with_spaces(tmp_path: Path) -> None:
    target = tmp_path / "Application Support" / "scheduled.db"
    target.parent.mkdir()
    target.write_text("live", encoding="utf-8")
    context = _context(tmp_path, product_source=f'PRODUCT_INPUT = "{target}"\n')

    decision = context.manager().evaluate(str(target))

    assert not decision.allowed
    assert "origin/main" in decision.reason


def test_dirty_worktree_is_blocked(tmp_path: Path) -> None:
    context = _context(tmp_path)
    worktree = context.repo.parent / "dirty-worktree"
    _git(context.repo, "worktree", "add", "-b", "dirty-branch", str(worktree), "main")
    (worktree / "README.md").write_text("modified\n", encoding="utf-8")
    status = _git(
        worktree,
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain",
        "--untracked-files=all",
    )
    assert status == "M README.md"
    decision = context.manager().evaluate(str(worktree))

    assert not decision.allowed
    assert "未提交改動" in decision.reason


def test_ignored_scratch_data_is_blocked_with_ignored_artifact_reason(tmp_path: Path) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "ignored-scratch-worktree")
    _ignore_worktree_paths(worktree, ".task-data/")
    scratch_data = worktree / ".task-data/research.sqlite3"
    scratch_data.parent.mkdir()
    scratch_data.write_bytes(b"keep this data")

    ordinary_status = _git(
        worktree,
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain",
        "--untracked-files=all",
    )
    ignored_status = _git(
        worktree,
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--ignored=matching",
    )
    assert ordinary_status == ""
    assert ignored_status == "!! .task-data/"

    decision = context.manager().evaluate(str(worktree))

    assert not decision.allowed
    assert decision.action == "none"
    assert "IGNORED_ARTIFACTS" in decision.reason
    assert "!! .task-data/" in decision.reason


def test_ignored_artifacts_still_block_container_overlapping_worktree(tmp_path: Path) -> None:
    context = _context(tmp_path)
    container = tmp_path / "nested-worktree-container"
    container.mkdir()
    worktree = _new_pushed_worktree(context, container / "inner-worktree")
    _ignore_worktree_paths(worktree, ".task-data/")
    scratch_data = worktree / ".task-data/research.sqlite3"
    scratch_data.parent.mkdir()
    scratch_data.write_bytes(b"keep this data")

    decision = context.manager().evaluate(str(container))

    assert not decision.allowed
    assert "目標與受保護 worktree 重疊" in decision.reason
    assert "IGNORED_ARTIFACTS" in decision.reason
    assert "!! .task-data/" in decision.reason


def test_ignored_regenerable_cache_files_do_not_mark_worktree_dirty(tmp_path: Path) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "cache-only-worktree")
    ignored_paths = (
        "src/__pycache__/module.pyc",
        ".pytest_cache/v/cache/nodeids",
        ".ruff_cache/0/cache",
        ".mypy_cache/3.13/cache",
        "node_modules/pkg/index.js",
        ".coverage",
        "build/module.pyc",
        "build/module.pyo",
    )
    _ignore_worktree_paths(
        worktree,
        "__pycache__/",
        ".pytest_cache/",
        ".ruff_cache/",
        ".mypy_cache/",
        "node_modules/",
        ".coverage",
        "*.pyc",
        "*.pyo",
    )
    for relative_path in ignored_paths:
        cache_file = worktree / relative_path
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text("regenerable cache\n", encoding="utf-8")
    _age_pushed_worktree(context, worktree)
    status = _git(
        worktree,
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--ignored=matching",
    )
    assert status
    assert all(line.startswith("!! ") for line in status.splitlines())

    decision = context.manager().evaluate(str(worktree))

    assert decision.allowed
    assert decision.action == "worktree_remove"


@pytest.mark.parametrize(
    ("relative_path", "ignore_pattern"),
    [
        (".task-data/x", ".task-data/"),
        ("db/formal.sqlite3", "*.sqlite3"),
        (".env", ".env"),
    ],
)
def test_non_cache_ignored_file_still_blocks_worktree_removal(
    tmp_path: Path, relative_path: str, ignore_pattern: str
) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "other-ignored-worktree")
    _ignore_worktree_paths(worktree, ignore_pattern)
    ignored_file = worktree / relative_path
    ignored_file.parent.mkdir(parents=True, exist_ok=True)
    ignored_file.write_text("keep protected\n", encoding="utf-8")
    status = _git(
        worktree,
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--ignored=matching",
    )
    assert status
    assert all(line.startswith("!! ") for line in status.splitlines())

    decision = context.manager().evaluate(str(worktree))

    assert not decision.allowed
    assert "IGNORED_ARTIFACTS" in decision.reason
    assert relative_path.split("/")[0] in decision.reason


def test_ignored_cache_mixed_with_other_ignored_file_still_blocks_worktree_removal(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "mixed-ignored-worktree")
    _ignore_worktree_paths(worktree, "__pycache__/", ".env")
    cache_file = worktree / "src/__pycache__/module.pyc"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text("cache\n", encoding="utf-8")
    (worktree / ".env").write_text("secret\n", encoding="utf-8")
    status = _git(
        worktree,
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--ignored=matching",
    )
    assert status
    assert all(line.startswith("!! ") for line in status.splitlines())

    decision = context.manager().evaluate(str(worktree))

    assert not decision.allowed
    assert "IGNORED_ARTIFACTS" in decision.reason
    assert ".env" in decision.reason


@pytest.mark.parametrize("change", ["tracked", "untracked"])
def test_tracked_modification_and_unignored_untracked_file_still_block(
    tmp_path: Path, change: str
) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / f"{change}-dirty-worktree")
    if change == "tracked":
        (worktree / "README.md").write_text("modified\n", encoding="utf-8")
    else:
        (worktree / "new-file.txt").write_text("untracked\n", encoding="utf-8")
    status = _git(
        worktree,
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
    )
    assert status == ("M README.md" if change == "tracked" else "?? new-file.txt")

    decision = context.manager().evaluate(str(worktree))

    assert not decision.allowed
    assert "未提交改動" in decision.reason


def test_exact_protected_worktree_path_remains_blocked_with_cache_only_status(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "protected-cache-worktree")
    _ignore_worktree_paths(worktree, "__pycache__/")
    cache_file = worktree / "src/__pycache__/module.pyc"
    cache_file.parent.mkdir(parents=True)
    cache_file.write_text("cache\n", encoding="utf-8")
    _write_fixed_path(context, worktree)
    status = _git(
        worktree,
        "-c",
        "core.fsmonitor=false",
        "status",
        "--porcelain=v1",
        "--untracked-files=all",
        "--ignored=matching",
    )
    assert status
    assert all(line.startswith("!! ") for line in status.splitlines())

    decision = context.manager().evaluate(str(worktree))

    assert not decision.allowed
    assert "目標與保護項重疊" in decision.reason
    assert "tools/protected_paths.txt" in decision.reason


def test_unpushed_commit_worktree_is_blocked(tmp_path: Path) -> None:
    context = _context(tmp_path)
    worktree = context.repo.parent / "unpushed-worktree"
    _git(context.repo, "worktree", "add", "-b", "unpushed-branch", str(worktree), "main")
    (worktree / "local-only.txt").write_text("local\n", encoding="utf-8")
    _git(worktree, "add", "local-only.txt")
    _git(worktree, "commit", "-m", "unpublished commit")
    decision = context.manager().evaluate(str(worktree))

    assert not decision.allowed
    assert "未推送 commit" in decision.reason


def test_batch_upstream_snapshot_preserves_unpushed_detection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    clean = _new_pushed_worktree(context, tmp_path / "clean-upstream", "clean-upstream")
    ahead = _new_pushed_worktree(context, tmp_path / "ahead-upstream", "ahead-upstream")
    pushed_without_upstream = _new_pushed_worktree(
        context, tmp_path / "pushed-without-upstream", "pushed-without-upstream"
    )
    _git(pushed_without_upstream, "branch", "--unset-upstream")
    (ahead / "local-only.txt").write_text("local\n", encoding="utf-8")
    _git(ahead, "add", "local-only.txt")
    _git(ahead, "commit", "-m", "local ahead commit")
    untracked = tmp_path / "no-upstream"
    _git(context.repo, "worktree", "add", "-b", "no-upstream", str(untracked), "main")
    (untracked / "local-only.txt").write_text("local\n", encoding="utf-8")
    _git(untracked, "add", "local-only.txt")
    _git(untracked, "commit", "-m", "local untracked commit")

    manager = context.manager()
    manager._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]
    commands: list[tuple[str, ...]] = []
    original_run = manager._run  # pyright: ignore[reportPrivateUsage]

    def record_command(argv: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        commands.append(tuple(argv))
        return original_run(argv, cwd=cwd)

    monkeypatch.setattr(manager, "_run", record_command)

    assert manager._has_unpushed_commits(  # pyright: ignore[reportPrivateUsage]
        clean, branch_ref="refs/heads/clean-upstream", head=_git(clean, "rev-parse", "HEAD")
    ) == (False, None)
    assert manager._has_unpushed_commits(  # pyright: ignore[reportPrivateUsage]
        ahead, branch_ref="refs/heads/ahead-upstream", head=_git(ahead, "rev-parse", "HEAD")
    ) == (True, None)
    assert manager._has_unpushed_commits(  # pyright: ignore[reportPrivateUsage]
        pushed_without_upstream,
        branch_ref="refs/heads/pushed-without-upstream",
        head=_git(pushed_without_upstream, "rev-parse", "HEAD"),
    ) == (False, None)
    assert manager._has_unpushed_commits(  # pyright: ignore[reportPrivateUsage]
        untracked, branch_ref="refs/heads/no-upstream", head=_git(untracked, "rev-parse", "HEAD")
    ) == (True, None)

    upstream_queries = [command for command in commands if "for-each-ref" in command]
    remote_contains_queries = [command for command in commands if "--contains" in command]
    remote_reachable_queries = [
        command for command in commands if "rev-list" in command and "--remotes" in command
    ]
    assert len(upstream_queries) == 1
    assert remote_contains_queries == []
    assert len(remote_reachable_queries) == 1
    assert not any("rev-parse" in command or "--count" in command for command in commands)


def test_batch_remote_commit_snapshot_failure_blocks_unpushed_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    manager = context.manager()
    manager._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]
    original_run = manager._run  # pyright: ignore[reportPrivateUsage]

    def fail_remote_snapshot(
        argv: list[str], *, cwd: Path
    ) -> subprocess.CompletedProcess[str]:
        if "rev-list" in argv and "--remotes" in argv:
            return subprocess.CompletedProcess(argv, 1, "", "remote snapshot failed")
        return original_run(argv, cwd=cwd)

    monkeypatch.setattr(manager, "_run", fail_remote_snapshot)
    unpushed, error = manager._has_unpushed_commits(  # pyright: ignore[reportPrivateUsage]
        tmp_path / "no-upstream", branch_ref="refs/heads/no-upstream", head="a" * 40
    )

    assert unpushed
    assert error is not None
    assert "remote snapshot failed" in error


def test_open_pr_branch_blocks_worktree_removal(tmp_path: Path) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, context.repo.parent / "pr-worktree", "open-pr-branch")
    context.external.gh_rows = [{"headRefName": "open-pr-branch"}]

    decision = context.manager().evaluate(str(worktree))

    assert not decision.allowed
    assert "開啟中的 PR" in decision.reason
    child_decision = context.manager().evaluate(str(worktree / "README.md"))
    assert not child_decision.allowed
    assert "開啟中的 PR 分支 worktree" in child_decision.reason


def test_gh_failure_blocks_worktree_removal(tmp_path: Path) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, context.repo.parent / "gh-failure-worktree")
    context.external.gh_error = "network unavailable"

    decision = context.manager().evaluate(str(worktree))

    assert not decision.allowed
    assert "gh pr list 失敗" in decision.reason
    assert worktree.is_dir()


def test_clean_pushed_worktree_can_be_removed_without_force(tmp_path: Path) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, context.repo.parent / "clean-pushed-worktree")
    _age_pushed_worktree(context, worktree)
    output = io.StringIO()

    status = context.manager().run(
        str(worktree), execute=True, stdin=FakeInput("y\n", interactive=True), stdout=output
    )

    assert status == 0
    assert not worktree.exists()
    assert "worktree 已用 git worktree remove 移除" in output.getvalue()
    remove_calls = [
        call for call in context.external.calls if "worktree" in call and "remove" in call
    ]
    assert len(remove_calls) == 1
    assert "--force" not in remove_calls[0]
    status_calls = [call for call in context.external.calls if "status" in call]
    assert status_calls
    assert all("core.fsmonitor=false" in call for call in status_calls)
    assert not any("clean" in call for call in context.external.calls)
    assert _log_records(context)[0]["result"] == "WORKTREE_REMOVED"


def test_worktree_remove_timeout_scales_and_reports_read_only_diagnostics(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "timeout-worktree")
    for index in range(3):
        (worktree / f"extra-{index}.txt").write_text("extra\n", encoding="utf-8")
    _git(worktree, "add", "extra-0.txt", "extra-1.txt", "extra-2.txt")
    _git(worktree, "commit", "-m", "add timeout fixtures")
    _git(worktree, "push")
    _age_pushed_worktree(context, worktree)
    file_count = sum(1 for path in worktree.rglob("*") if path.is_file() or path.is_symlink())
    expected_timeout = min(
        msa_delete.WORKTREE_REMOVE_MAX_TIMEOUT_SECONDS,
        msa_delete.WORKTREE_REMOVE_BASE_TIMEOUT_SECONDS
        + file_count * msa_delete.WORKTREE_REMOVE_SECONDS_PER_FILE,
    )
    observed_timeouts: list[int] = []
    original_runner = context.external.run

    def timeout_runner(
        argv: list[str], *, cwd: Path | None = None, timeout: int = 30
    ) -> subprocess.CompletedProcess[str]:
        if "worktree" in argv and "remove" in argv:
            context.external.calls.append(argv)
            observed_timeouts.append(timeout)
            return subprocess.CompletedProcess(
                argv, msa_delete.COMMAND_TIMEOUT_RETURN_CODE, "", "timed out"
            )
        return original_runner(argv, cwd=cwd, timeout=timeout)

    monkeypatch.setattr(context.external, "run", timeout_runner)
    output = io.StringIO()
    status = context.manager().run(
        str(worktree), execute=True, stdin=FakeInput("y\n", interactive=True), stdout=output
    )

    assert status == 1
    assert observed_timeouts == [expected_timeout]
    assert expected_timeout > msa_delete.WORKTREE_REMOVE_BASE_TIMEOUT_SECONDS
    assert (
        min(
            msa_delete.WORKTREE_REMOVE_BASE_TIMEOUT_SECONDS
            + 10_000 * msa_delete.WORKTREE_REMOVE_SECONDS_PER_FILE,
            msa_delete.WORKTREE_REMOVE_MAX_TIMEOUT_SECONDS,
        )
        == msa_delete.WORKTREE_REMOVE_MAX_TIMEOUT_SECONDS
    )
    assert "部分移除" in output.getvalue()
    assert "git worktree list：仍列出目標登記" in output.getvalue()
    assert "git worktree prune --dry-run --verbose：dry-run 沒有可修剪登記" in output.getvalue()
    assert "未執行 prune" in output.getvalue()
    assert worktree.is_dir()
    prune_calls = [call for call in context.external.calls if "prune" in call]
    assert prune_calls
    assert all("--dry-run" in call for call in prune_calls)
    assert _log_records(context)[0]["result"] == "WORKTREE_REMOVE_TIMED_OUT"


def test_file_moves_to_trash_after_confirmation_and_is_logged(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target = tmp_path / "remove-me.txt"
    target.write_text("move", encoding="utf-8")
    output = io.StringIO()

    status = context.manager().run(
        str(target), execute=True, stdin=FakeInput("y\n", interactive=True), stdout=output
    )

    assert status == 0
    assert not target.exists()
    trashed = list(context.trash.iterdir())
    assert len(trashed) == 1
    assert trashed[0].read_text(encoding="utf-8") == "move"
    records = _log_records(context)
    assert len(records) == 1
    assert records[0]["result"] == "MOVED_TO_TRASH"
    assert records[0]["target"] == str(target)


def test_trash_permission_preflight_fails_before_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    target = tmp_path / "permission-probe-target.txt"
    target.write_text("keep", encoding="utf-8")

    def deny_mkstemp(*_args: object, **_kwargs: object) -> tuple[int, str]:
        raise PermissionError("Operation not permitted")

    monkeypatch.setattr(msa_delete.tempfile, "mkstemp", deny_mkstemp)
    output = io.StringIO()
    status = context.manager().run(
        str(target), execute=True, stdin=FakeInput("y\n", interactive=True), stdout=output
    )

    assert status == 1
    assert "Trash 寫入預檢失敗（終端機權限問題）" in output.getvalue()
    assert "macOS「終端機」App" in output.getvalue()
    assert "請輸入 y 確認執行" not in output.getvalue()
    assert target.read_text(encoding="utf-8") == "keep"
    assert not context.trash.exists()
    assert _log_records(context)[0]["result"] == "BLOCKED"

    target_list = tmp_path / "targets.txt"
    target_list.write_text(f"{target}\n", encoding="utf-8")
    batch_output = io.StringIO()
    batch_status = msa_delete.main(
        ["--execute", "--from-list", str(target_list)],
        runtime=context.runtime(),
        stdin=FakeInput("y\n", interactive=True),
        stdout=batch_output,
    )

    assert batch_status == 1
    assert "Trash 寫入預檢失敗（終端機權限問題）" in batch_output.getvalue()
    assert "請輸入一次小寫 y 確認執行整批" not in batch_output.getvalue()
    assert target.read_text(encoding="utf-8") == "keep"


def test_confirmation_timeout_cancels_without_moving_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    target = tmp_path / "timeout-target.txt"
    target.write_text("keep", encoding="utf-8")
    monkeypatch.setattr(msa_delete, "CONFIRMATION_TIMEOUT_SECONDS", 0.001, raising=False)

    class SlowInput(FakeInput):
        def readline(self, size: int = -1) -> str:
            time.sleep(0.05)
            return "y\n"

    output = io.StringIO()
    status = context.manager().run(
        str(target), execute=True, stdin=SlowInput("y\n", interactive=True), stdout=output
    )

    assert status != 0
    assert target.read_text(encoding="utf-8") == "keep"
    assert not context.trash.exists()
    assert "逾時" in output.getvalue()
    assert _log_records(context)[0]["result"] == "CONFIRMATION_TIMED_OUT"


def test_changed_delete_script_after_confirmation_is_rejected(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    targets = [tmp_path / "stale-script-first.txt", tmp_path / "stale-script-second.txt"]
    for target in targets:
        target.write_text("keep", encoding="utf-8")
    target_list = tmp_path / "targets.txt"
    target_list.write_text("".join(f"{target}\n" for target in targets), encoding="utf-8")
    script = context.repo / "tools/msa_delete.py"

    class ChangingInput(FakeInput):
        def readline(self, size: int = -1) -> str:
            script.write_text("# changed during confirmation\n", encoding="utf-8")
            return super().readline(size)

    output = io.StringIO()
    status = msa_delete.main(
        ["--execute", "--from-list", str(target_list)],
        runtime=context.runtime(),
        stdin=ChangingInput("y\n", interactive=True),
        stdout=output,
    )

    assert status != 0
    assert all(target.read_text(encoding="utf-8") == "keep" for target in targets)
    assert not context.trash.exists()
    assert "tools/msa_delete.py" in output.getvalue()
    assert [record["result"] for record in _log_records(context)] == [
        "PREVIEW_ONLY",
        "PREVIEW_ONLY",
        "BLOCKED_ON_RECHECK",
        "BLOCKED_ON_RECHECK",
    ]


def test_changed_protected_paths_after_confirmation_is_rejected(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    target = tmp_path / "stale-protected-paths-target.txt"
    target.write_text("keep", encoding="utf-8")

    class ChangingInput(FakeInput):
        def readline(self, size: int = -1) -> str:
            with context.protected_file.open("a", encoding="utf-8") as handle:
                handle.write("# harmless content change\n")
            return super().readline(size)

    output = io.StringIO()
    status = context.manager().run(
        str(target), execute=True, stdin=ChangingInput("y\n", interactive=True), stdout=output
    )

    assert status != 0
    assert target.read_text(encoding="utf-8") == "keep"
    assert not context.trash.exists()
    assert "protected_paths.txt" in output.getvalue()
    assert _log_records(context)[0]["result"] == "BLOCKED_ON_RECHECK"


def test_fast_forward_with_changed_clone_guard_hash_is_rejected(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target = tmp_path / "changed-clone-guard-target.txt"
    target.write_text("keep", encoding="utf-8")
    origin = Path(_git(context.repo, "remote", "get-url", "origin"))
    publisher = tmp_path / "publisher"
    _git(tmp_path, "clone", str(origin), str(publisher))
    _git(publisher, "config", "user.name", "MSA G2 test")
    _git(publisher, "config", "user.email", "msa-g2-test@example.invalid")

    class AdvancingInput(FakeInput):
        def readline(self, size: int = -1) -> str:
            (publisher / "README.md").write_text("origin advanced\n", encoding="utf-8")
            _git(publisher, "add", "README.md")
            _git(publisher, "commit", "-m", "advance origin main")
            _git(publisher, "push", "origin", "main")
            _git(context.repo, "fetch", "origin")
            _git(context.repo, "merge", "--ff-only", "origin/main")
            with (context.repo / "tools/msa_scratch_clone_guard.py").open(
                "a", encoding="utf-8"
            ) as handle:
                handle.write("# changed during confirmation\n")
            return super().readline(size)

    output = io.StringIO()
    status = context.manager().run(
        str(target), execute=True, stdin=AdvancingInput("y\n", interactive=True), stdout=output
    )

    assert status != 0
    assert target.read_text(encoding="utf-8") == "keep"
    assert "msa_scratch_clone_guard.py 的 SHA-256 在確認期間改變" in output.getvalue()
    assert _log_records(context)[0]["result"] == "BLOCKED_ON_RECHECK"


def test_local_commit_ahead_of_origin_is_rejected_after_confirmation(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target = tmp_path / "local-ahead-target.txt"
    target.write_text("keep", encoding="utf-8")

    class LocalCommitInput(FakeInput):
        def readline(self, size: int = -1) -> str:
            (context.repo / "README.md").write_text("local only\n", encoding="utf-8")
            _git(context.repo, "add", "README.md")
            _git(context.repo, "commit", "-m", "local commit during confirmation")
            return super().readline(size)

    output = io.StringIO()
    status = context.manager().run(
        str(target), execute=True, stdin=LocalCommitInput("y\n", interactive=True), stdout=output
    )

    assert status != 0
    assert target.read_text(encoding="utf-8") == "keep"
    assert "主 checkout HEAD 不等於 origin/main" in output.getvalue()
    assert _log_records(context)[0]["result"] == "BLOCKED_ON_RECHECK"


def test_non_descendant_head_change_is_rejected_after_confirmation(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target = tmp_path / "non-descendant-target.txt"
    target.write_text("keep", encoding="utf-8")

    class NonDescendantInput(FakeInput):
        def readline(self, size: int = -1) -> str:
            _git(context.repo, "switch", "--orphan", "unrelated-history")
            (context.repo / "README.md").write_text("unrelated\n", encoding="utf-8")
            _git(context.repo, "add", "README.md")
            _git(context.repo, "commit", "-m", "create unrelated root commit")
            return super().readline(size)

    output = io.StringIO()
    status = context.manager().run(
        str(target),
        execute=True,
        stdin=NonDescendantInput("y\n", interactive=True),
        stdout=output,
    )

    assert status != 0
    assert target.read_text(encoding="utf-8") == "keep"
    assert "不是預覽時 HEAD 的後代" in output.getvalue()
    assert _log_records(context)[0]["result"] == "BLOCKED_ON_RECHECK"


def test_unrelated_remote_advance_without_local_fast_forward_is_executed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    target = tmp_path / "remote-ahead-target.txt"
    target.write_text("keep", encoding="utf-8")
    origin = Path(_git(context.repo, "remote", "get-url", "origin"))
    publisher = tmp_path / "publisher"
    _git(tmp_path, "clone", str(origin), str(publisher))
    _git(publisher, "config", "user.name", "MSA G2 test")
    _git(publisher, "config", "user.email", "msa-g2-test@example.invalid")

    class RemoteOnlyAdvanceInput(FakeInput):
        def readline(self, size: int = -1) -> str:
            (publisher / "README.md").write_text("origin advanced\n", encoding="utf-8")
            _git(publisher, "add", "README.md")
            _git(publisher, "commit", "-m", "advance origin main")
            _git(publisher, "push", "origin", "main")
            return super().readline(size)

    executed = _record_executions(monkeypatch)
    output = io.StringIO()
    status = context.manager().run(
        str(target),
        execute=True,
        stdin=RemoteOnlyAdvanceInput("y\n", interactive=True),
        stdout=output,
    )

    assert status == 0
    assert executed == [str(target)]
    assert "main 前進 1 個提交，與刪除工具無關" in output.getvalue()
    assert _log_records(context)[0]["result"] == "MOVED_TO_TRASH"


def test_main_fast_forward_after_confirmation_is_rechecked_and_executed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    target = tmp_path / "fast-forward-target.txt"
    target.write_text("keep", encoding="utf-8")
    origin = Path(_git(context.repo, "remote", "get-url", "origin"))
    publisher = tmp_path / "publisher"
    _git(tmp_path, "clone", str(origin), str(publisher))
    _git(publisher, "config", "user.name", "MSA G2 test")
    _git(publisher, "config", "user.email", "msa-g2-test@example.invalid")

    class AdvancingInput(FakeInput):
        def readline(self, size: int = -1) -> str:
            (publisher / "README.md").write_text("origin advanced\n", encoding="utf-8")
            _git(publisher, "add", "README.md")
            _git(publisher, "commit", "-m", "advance origin main")
            _git(publisher, "push", "origin", "main")
            _git(context.repo, "fetch", "origin")
            _git(context.repo, "merge", "--ff-only", "origin/main")
            return super().readline(size)

    executed: list[str] = []

    def fake_execute(
        _manager: msa_delete.DeleteManager, decision: msa_delete.Decision
    ) -> tuple[str, str]:
        executed.append(decision.target)
        return "MOVED_TO_TRASH", "synthetic fixture action"

    monkeypatch.setattr(msa_delete.DeleteManager, "_execute", fake_execute)
    output = io.StringIO()
    status = context.manager().run(
        str(target), execute=True, stdin=AdvancingInput("y\n", interactive=True), stdout=output
    )

    assert status == 0
    assert executed == [str(target)]
    assert target.read_text(encoding="utf-8") == "keep"
    assert "主 checkout HEAD 已前進" in output.getvalue()
    assert "已作廢依舊 HEAD 建立的快取" in output.getvalue()
    record = _log_records(context)[0]
    assert record["result"] == "MOVED_TO_TRASH"
    assert len(str(record["main_head_preview"])) == 40
    assert record["main_head_execute"] == _git(context.repo, "rev-parse", "HEAD")


def test_main_fast_forward_blocks_new_product_reference_and_executes_other_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    allowed_target = tmp_path / "still-allowed.txt"
    newly_protected_target = tmp_path / "new-product-input.txt"
    allowed_target.write_text("keep", encoding="utf-8")
    newly_protected_target.write_text("keep", encoding="utf-8")
    target_list = tmp_path / "targets.txt"
    target_list.write_text(f"{allowed_target}\n{newly_protected_target}\n", encoding="utf-8")
    origin = Path(_git(context.repo, "remote", "get-url", "origin"))
    publisher = tmp_path / "publisher"
    _git(tmp_path, "clone", str(origin), str(publisher))
    _git(publisher, "config", "user.name", "MSA G2 test")
    _git(publisher, "config", "user.email", "msa-g2-test@example.invalid")

    class AdvancingInput(FakeInput):
        def readline(self, size: int = -1) -> str:
            (publisher / "src/lottolab/product.py").write_text(
                f"PRODUCT_INPUT = {str(newly_protected_target)!r}\n", encoding="utf-8"
            )
            _git(publisher, "add", "src/lottolab/product.py")
            _git(publisher, "commit", "-m", "add a product file reference")
            _git(publisher, "push", "origin", "main")
            _git(context.repo, "fetch", "origin")
            _git(context.repo, "merge", "--ff-only", "origin/main")
            return super().readline(size)

    executed: list[str] = []

    def fake_execute(
        _manager: msa_delete.DeleteManager, decision: msa_delete.Decision
    ) -> tuple[str, str]:
        executed.append(decision.target)
        return "MOVED_TO_TRASH", "synthetic fixture action"

    monkeypatch.setattr(msa_delete.DeleteManager, "_execute", fake_execute)
    output = io.StringIO()
    status = msa_delete.main(
        ["--execute", "--from-list", str(target_list)],
        runtime=context.runtime(),
        stdin=AdvancingInput("y\n", interactive=True),
        stdout=output,
    )

    assert status == 0
    assert executed == [str(allowed_target)]
    assert "主 checkout HEAD 已前進" in output.getvalue()
    records = _log_records(context)
    assert [record["result"] for record in records] == [
        "PREVIEW_ONLY",
        "PREVIEW_ONLY",
        "MOVED_TO_TRASH",
        "BLOCKED_ON_RECHECK",
    ]
    execution_records = records[-2:]
    preview_head = _git(context.repo, "rev-parse", "HEAD^")
    execute_head = _git(context.repo, "rev-parse", "HEAD")
    assert all(record["main_head_preview"] == preview_head for record in execution_records)
    assert all(record["main_head_execute"] == execute_head for record in execution_records)
    assert str(newly_protected_target) in str(records[-1]["reason"])


def test_data_directory_and_main_checkout_are_always_blocked(tmp_path: Path) -> None:
    context = _context(tmp_path)
    data = context.repo / "data"
    data.mkdir()
    (data / "formal.db").write_text("formal", encoding="utf-8")
    _write_fixed_path(context, data)

    data_decision = context.manager().evaluate(str(data))
    repo_decision = context.manager().evaluate(str(context.repo))

    assert not data_decision.allowed
    assert "protected_paths.txt" in data_decision.reason
    assert not repo_decision.allowed
    assert "主 checkout" in repo_decision.reason


def test_confirmation_requires_exact_lowercase_y(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target = tmp_path / "keep-after-no.txt"
    target.write_text("keep", encoding="utf-8")

    status = context.manager().run(
        str(target), execute=True, stdin=FakeInput("Y\n", interactive=True), stdout=io.StringIO()
    )

    assert status == 1
    assert target.exists()
    assert not context.trash.exists()
    assert _log_records(context)[0]["result"] == "CONFIRMATION_DECLINED"


def test_cli_has_no_confirmation_bypass_flag(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target = tmp_path / "must-remain.txt"
    target.write_text("keep", encoding="utf-8")

    with pytest.raises(SystemExit):
        msa_delete.main(
            ["--execute", "--yes", str(target)],
            runtime=context.runtime(),
            stdin=FakeInput("y\n", interactive=True),
            stdout=io.StringIO(),
        )

    assert target.read_text(encoding="utf-8") == "keep"
    assert not context.trash.exists()


def test_protected_paths_file_contains_g2_fixed_items() -> None:
    protected_file = Path(msa_delete.__file__).parent / "protected_paths.txt"
    contents = protected_file.read_text(encoding="utf-8")
    task_data = "/Users/kelvin/VibeCoding-WorkSpace/.task-data/"
    local_task_data = "/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.task-data/"
    local_worktrees = "/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis/.worktrees/"
    known_artifacts = (
        "NUMBER2_A_H12_TEMPORAL_TRIPLE_MOTIF_K5_REPLAY_R1",
        "NUMBER2_A_H13_TEMPORAL_PAIR_GRAPH_K5_REPLAY_R1",
        "NUMBER2_A_H10_DIRECT_TICKET_INTERACTION_K5_REPLAY_R1",
        "NUMBER2_A_H09_DISPERSION_RELIABILITY_K5_REPLAY_R1",
        "NUMBER2_A_H06_CONDITIONAL_MINORITY_K5_REPLAY_R1",
        "NUMBER2_A_H05_REGIME_CONSENSUS_K5_REPLAY_R1",
        "NUMBER2_A_H02_ERROR_GRAPH_PAIR_K5_REPLAY_R1",
        "NUMBER2_A_H21_CONDITIONAL_SUPPRESSION_K5_REPLAY_R1",
    )

    assert "com.lottolab.b649-goalc-r1" in contents
    assert "B649_PRODUCTION_56c9715ca60bb9af3afe3b5faae83b0dc0471d8f" in contents
    assert "B649_OPERATIONAL_PREDICTION_LOOP_R1" in contents
    assert "T539_OPERATIONAL_PREDICTION_LOOP_R1" in contents
    assert "P638_OPERATIONAL_PREDICTION_LOOP_R1" in contents
    assert f"{task_data}20261102/" in contents
    assert f"{local_task_data}20261102/" not in contents
    assert f"{local_task_data}20261103/" in contents
    assert f"{task_data}20261103/" in contents
    for task_id in known_artifacts:
        assert f"{task_data}{task_id}/" in contents
    assert (
        "/Users/kelvin/VibeCoding-WorkSpace/.task-data/NUMBER2_1028_R_K235_INCREMENTAL_RANK_099_R1/"
        in contents
    )
    assert (
        "/Users/kelvin/VibeCoding-WorkSpace/.worktrees/MathStatisticalAnalysis/"
        "B649_PRODUCTION_56c9715ca60bb9af3afe3b5faae83b0dc0471d8f/"
        in contents
    )
    assert (
        "/Users/kelvin/VibeCoding-WorkSpace/.worktrees/MathStatisticalAnalysis/"
        "B649_PRODUCTION_a124f55d2713b7ecb7fa071abb4c224a5b8853e5/"
        in contents
    )
    assert (
        "/Users/kelvin/VibeCoding-WorkSpace/.worktrees/MathStatisticalAnalysis/"
        "B649_K20_MIN_S2_CURSOR_DYNAMIC_OWNER_CHASE_R25/"
        in contents
    )
    assert (
        "/Users/kelvin/VibeCoding-WorkSpace/.worktrees/MathStatisticalAnalysis/"
        "B649_K20_MIN_S2_OWNER_LEDGER_RECONCILE_AND_REFINE_R24/"
        in contents
    )
    assert (
        "/Users/kelvin/VibeCoding-WorkSpace/.worktrees/MathStatisticalAnalysis/"
        not in {line.strip() for line in contents.splitlines()}
    )
    assert f"{local_worktrees}MathStatisticalAnalysis/" not in contents
    assert f"{local_task_data}_scratch/" in contents
    assert "/data/" in contents


def test_scratch_container_is_protected_but_children_are_allowed(tmp_path: Path) -> None:
    main_checkout = (tmp_path / "main-checkout").resolve()
    scratch = main_checkout / ".task-data/_scratch"
    scratch.mkdir(parents=True)
    child = scratch / "candidate.txt"
    child.write_text("preview", encoding="utf-8")
    context = _context(tmp_path, main_checkout=main_checkout)
    _write_fixed_path(context, scratch)

    scratch_decision = context.manager().evaluate(str(scratch))
    child_decision = context.manager().evaluate(str(child))

    assert not scratch_decision.allowed
    assert "tools/protected_paths.txt" in scratch_decision.reason
    assert child_decision.allowed


def test_protected_paths_are_present_or_marked_reserved(tmp_path: Path) -> None:
    protected_file = Path(msa_delete.__file__).parent / "protected_paths.txt"
    fixture_root = tmp_path / "protected-path-fixtures"
    pending_comments: list[str] = []

    for raw_line in protected_file.read_text(encoding="utf-8").splitlines():
        value = raw_line.strip()
        if not value:
            continue
        if value.startswith("#"):
            pending_comments.append(value[1:].strip())
            continue
        if not Path(value).is_absolute():
            pending_comments.clear()
            continue
        fixture_path = fixture_root.joinpath(*Path(value).parts[1:])
        reserved = any(
            "預留" in comment or "reserved" in comment.lower() for comment in pending_comments
        )
        if not reserved:
            fixture_path.mkdir(parents=True, exist_ok=True)
        if not fixture_path.exists():
            assert any(
                "預留" in comment or "reserved" in comment.lower() for comment in pending_comments
            ), f"missing protected path must be marked reserved: {value}"
        pending_comments.clear()


def _protected_by_snapshot(snapshot: msa_delete.ProtectionSnapshot, path: Path) -> bool:
    candidate = path.resolve(strict=False)
    for protection in snapshot.paths:
        protected = protection.path.resolve(strict=False)
        if protection.container:
            if protected == candidate or candidate in protected.parents:
                return True
        elif (
            protected == candidate
            or protected in candidate.parents
            or candidate in protected.parents
        ):
            return True
    return False


def test_pinned_product_paths_are_protected(tmp_path: Path) -> None:
    source_candidates = {research_backtests.DEFAULT_MANIFEST_PATH}
    for value in research_backtests.PINNED_SOURCE_FILES.values():
        path = value["path"]
        assert isinstance(path, str)
        source_candidates.add(Path(path))
    for value in research_backtests.PINNED_SOURCE_RECEIPTS.values():
        path = value["path"]
        assert isinstance(path, str)
        source_candidates.add(Path(path))
    known_research_artifacts = replay_backfill._KNOWN_RESEARCH_ARTIFACTS  # pyright: ignore[reportPrivateUsage]
    source_candidates.update(Path(artifact[0]) for artifact in known_research_artifacts)

    candidates = {
        tmp_path / "pinned-product-paths" / f"candidate-{index:02}"
        for index, _source in enumerate(sorted(source_candidates, key=str))
    }
    main_checkout = tmp_path / "main-checkout"
    main_checkout.mkdir()
    product_source = "\n".join(str(candidate) for candidate in sorted(candidates, key=str))
    context = _context(
        tmp_path,
        product_source=product_source,
        main_checkout=main_checkout,
    )

    snapshot = context.manager()._collect_protections()  # pyright: ignore[reportPrivateUsage]
    assert not snapshot.errors
    assert len(source_candidates) == 8 + 1 + len(research_backtests.PINNED_SOURCE_FILES) + len(
        research_backtests.PINNED_SOURCE_RECEIPTS
    )
    for candidate in candidates:
        assert _protected_by_snapshot(snapshot, candidate), str(candidate)


def test_current_worktree_product_references_exclude_sibling_worktree_root(
    tmp_path: Path,
) -> None:
    current_worktree = tmp_path / "external-worktree"
    current_worktree.mkdir()
    context = _context(tmp_path, main_checkout=current_worktree)
    manager = context.manager()
    references = manager._product_references(None)  # pyright: ignore[reportPrivateUsage]
    sibling_worktree_root = Path("/Users/kelvin/VibeCoding-WorkSpace/.task-worktrees")
    unsafe_references = [
        str(reference.path)
        for reference in references
        if reference.path == sibling_worktree_root
        or sibling_worktree_root in reference.path.parents
    ]

    assert unsafe_references == []


def test_database_source_to_target_map_paths_are_protected(tmp_path: Path) -> None:
    main_checkout = tmp_path / "main-checkout"
    map_path = main_checkout / "data/databases/source-to-target-map.json"
    locations_path = main_checkout / "data/databases/database-locations.json"
    map_path.parent.mkdir(parents=True)
    mappings: list[dict[str, object]] = []
    candidates: set[Path] = {map_path}
    for index in range(162):
        base = tmp_path / "mapped-databases" / f"row-{index:03}"
        row: dict[str, object] = {
            "source": str(base / "source.sqlite"),
            "target": str(base / "target.sqlite"),
            "backup": str(base / "backup.sqlite"),
            "source_identity": {
                "path": str(base / "identity-path.sqlite"),
                "realpath": str(base / "identity-realpath.sqlite"),
            },
        }
        mappings.append(row)
        for field_name in ("source", "target", "backup"):
            value = row.get(field_name)
            if isinstance(value, str) and value:
                candidates.add(Path(value))
        source_identity_value = row.get("source_identity", {})
        if isinstance(source_identity_value, dict):
            source_identity = cast(dict[str, object], source_identity_value)
            for field_name in ("path", "realpath"):
                value = source_identity.get(field_name)
                if isinstance(value, str) and value:
                    candidates.add(Path(value))
    assert len(mappings) == 162
    locations_path.write_text(json.dumps({"source_to_target_map": str(map_path)}), encoding="utf-8")
    map_path.write_text(json.dumps({"mappings": mappings}), encoding="utf-8")

    context = _context(tmp_path, main_checkout=main_checkout)
    context.protected_file.write_text("# synthetic fixed paths\n", encoding="utf-8")
    manager = context.manager()
    snapshot = manager._collect_protections()  # pyright: ignore[reportPrivateUsage]

    assert not snapshot.errors
    assert len(candidates) >= len(mappings)
    for candidate in candidates:
        assert _protected_by_snapshot(snapshot, candidate), str(candidate)


def test_batch_preview_reports_allowed_and_blocked_targets(tmp_path: Path) -> None:
    context = _context(tmp_path)
    allowed = tmp_path / "allowed.txt"
    blocked = tmp_path / "blocked.txt"
    allowed.write_text("allowed", encoding="utf-8")
    blocked.write_text("protected", encoding="utf-8")
    _write_fixed_path(context, blocked)
    target_list = tmp_path / "targets.txt"
    target_list.write_text(f"{allowed}\n{blocked}\n", encoding="utf-8")
    output = io.StringIO()

    status = msa_delete.main(
        ["--from-list", str(target_list)],
        runtime=context.runtime(),
        stdout=output,
    )

    assert status == 0
    assert "總數 2，允許 1，擋下 1" in output.getvalue()
    assert "邏輯大小合計 7 B" in output.getvalue()
    assert allowed.read_text(encoding="utf-8") == "allowed"
    assert blocked.read_text(encoding="utf-8") == "protected"
    assert [record["result"] for record in _log_records(context)] == [
        "PREVIEW_ONLY",
        "BLOCKED",
    ]


def test_batch_recent_use_assessments_are_bounded_and_keep_target_order(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    targets = [str(tmp_path / f"target-{index}") for index in range(12)]
    lock = threading.Lock()
    active = 0
    peak_active = 0

    def fake_assess(
        _manager: msa_delete.DeleteManager, target: str, *, now_ns: int | None = None
    ) -> msa_delete.RecentUseAssessment:
        nonlocal active, peak_active
        with lock:
            active += 1
            peak_active = max(peak_active, active)
        time.sleep(0.02)
        with lock:
            active -= 1
        return msa_delete.RecentUseAssessment(applicable=True, signals=(target,))

    monkeypatch.setattr(msa_delete, "assess_recent_use", fake_assess)
    results = msa_delete._batch_recent_use_assessments(  # pyright: ignore[reportPrivateUsage]
        context.manager(), targets, now_ns=1
    )

    assert [result.signals[0] for result in results] == targets
    assert 1 < peak_active <= 8


def test_execute_lock_blocks_preview_and_releases_for_next_execution(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    target = tmp_path / "target"
    target.write_text("keep", encoding="utf-8")
    context.log_root.mkdir()
    removed: list[str] = []

    def fake_execute(
        _manager: msa_delete.DeleteManager, decision: msa_delete.Decision
    ) -> tuple[str, str]:
        removed.append(decision.target)
        return "MOVED_TO_TRASH", "synthetic"

    monkeypatch.setattr(msa_delete.DeleteManager, "_execute", fake_execute)
    output = io.StringIO()
    with (context.log_root / "msa_delete.execute.lock").open("w+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        lock.write("pid=123，開始時間=synthetic")
        lock.flush()
        rc = msa_delete.main(
            ["--execute", str(target)],
            runtime=context.runtime(),
            stdin=FakeInput("y\n", interactive=True),
            stdout=output,
        )
        assert rc == 3
        assert "pid=123，開始時間=synthetic" in output.getvalue()
        assert "預覽" not in output.getvalue()
        assert context.external.calls == []
        assert removed == []

    rc = msa_delete.main(
        ["--execute", str(target)],
        runtime=context.runtime(),
        stdin=FakeInput("y\n", interactive=True),
        stdout=io.StringIO(),
    )
    assert rc == 0
    assert removed == [str(target)]
    assert target.read_text(encoding="utf-8") == "keep"


def test_confirmation_summary_precedes_batch_prompt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    first = tmp_path / "first"
    first.write_text("1234", encoding="utf-8")
    second = tmp_path / "second"
    os.link(first, second)
    blocked = tmp_path / "blocked"
    blocked.write_text("blocked", encoding="utf-8")
    _write_fixed_path(context, blocked)
    target_list = tmp_path / "targets"
    target_list.write_text(f"{first}\n{second}\n{blocked}\n", encoding="utf-8")

    def fake_measure(path: Path) -> msa_delete.PrivateSize:
        return msa_delete.PrivateSize({(path.stat().st_dev, path.stat().st_ino): 4})

    monkeypatch.setattr(msa_delete, "measure_private_size", fake_measure)
    output = io.StringIO()
    msa_delete.main(
        ["--execute", "--from-list", str(target_list)],
        runtime=context.runtime(),
        stdin=FakeInput("n\n", interactive=True),
        stdout=output,
    )
    before_prompt = output.getvalue().split("請輸入一次小寫 y 確認執行整批：", 1)[0]
    summary = before_prompt.split("========== 執行確認摘要 ==========", 1)[1]
    assert "允許 2，擋下 1" in summary
    assert "APFS 私有大小合計 4 B" in summary
    assert "確認逾時：1800 秒" in summary
    assert "等待截止台北時間：" in summary
    assert "+0800" in summary
    assert "若主 checkout 快轉至 origin/main，會依新 HEAD 逐項重查" in summary


def test_preview_does_not_acquire_execute_lock(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target = tmp_path / "target"
    target.write_text("keep", encoding="utf-8")
    context.log_root.mkdir()
    with (context.log_root / "msa_delete.execute.lock").open("w+", encoding="utf-8") as lock:
        fcntl.flock(lock.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        output = io.StringIO()
        rc = msa_delete.main([str(target)], runtime=context.runtime(), stdout=output)
    assert rc == 0
    assert "批次摘要" in output.getvalue()
    assert "另一份" not in output.getvalue()


def test_abbreviated_execute_cannot_bypass_lock(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target = tmp_path / "target"
    target.write_text("keep", encoding="utf-8")
    with pytest.raises(SystemExit) as error:
        msa_delete.main(
            ["--exec", str(target)],
            runtime=context.runtime(),
            stdin=FakeInput("y\n", interactive=True),
            stdout=io.StringIO(),
        )
    assert error.value.code == 2
    assert target.read_text(encoding="utf-8") == "keep"
    assert not context.trash.exists()


def test_private_size_preview_log_and_hardlink_deduplication(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    first = tmp_path / "first"
    first.write_bytes(b"1234")
    second = tmp_path / "second"
    os.link(first, second)
    target_list = tmp_path / "targets"
    target_list.write_text(f"{first}\n{second}\n", encoding="utf-8")

    def fake_measure(path: Path) -> msa_delete.PrivateSize:
        return msa_delete.PrivateSize({(path.stat().st_dev, path.stat().st_ino): 4})

    monkeypatch.setattr(msa_delete, "measure_private_size", fake_measure)
    output = io.StringIO()
    assert (
        msa_delete.main(["--from-list", str(target_list)], runtime=context.runtime(), stdout=output)
        == 0
    )
    text = output.getvalue()
    assert "邏輯大小合計 8 B" in text
    assert "APFS 私有大小合計 4 B" in text
    assert "批次私有大小合計接近 0" in text
    assert "tools/msa_clone_group_reclaim.py" in text
    assert "複本之間共用的區塊不在私有大小內，實際回收以執行後的 df 差值為準。" in text
    records = _log_records(context)
    assert len(records) == 2
    for record in records:
        assert set(record) == {
            "timestamp",
            "target",
            "result",
            "action",
            "reason",
            "size_bytes",
            "private_size_bytes",
        }
        assert all(
            isinstance(record[key], str)
            for key in ("timestamp", "target", "result", "action", "reason")
        )
        assert isinstance(record["size_bytes"], int)
        assert record["private_size_bytes"] == 4


def test_private_size_failure_is_unknown_and_does_not_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    target = tmp_path / "ordinary"
    target.write_bytes(b"abc")

    def fake_measure(path: Path) -> msa_delete.PrivateSize:
        return msa_delete.PrivateSize(None, "無法量測")

    monkeypatch.setattr(msa_delete, "measure_private_size", fake_measure)
    output = io.StringIO()
    assert context.manager().run(str(target), stdout=output) == 0
    assert "安全判斷：允許" in output.getvalue()
    assert "未知（無法量測）" in output.getvalue()
    assert "APFS 私有大小合計 未知" in output.getvalue()
    assert _log_records(context)[0]["private_size_bytes"] is None


def test_execute_reports_df_difference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    context = _context(tmp_path)
    target = tmp_path / "ordinary"
    target.write_bytes(b"abc")
    values = iter([(2048, None), (3072, None)])
    monkeypatch.setattr(msa_delete, "_data_volume_available", lambda: next(values))
    output = io.StringIO()
    assert (
        msa_delete.main(
            ["--execute", str(target)],
            runtime=context.runtime(),
            stdin=FakeInput("y\n", interactive=True),
            stdout=output,
        )
        == 0
    )
    assert not target.exists()
    assert "df 執行前可用量：2.0 KiB" in output.getvalue()
    assert "df 執行後可用量：3.0 KiB" in output.getvalue()
    assert "df 可用量差值：+1024 B" in output.getvalue()


def test_apfs_clone_private_size_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    if msa_delete.sys.platform != "darwin":
        pytest.skip("APFS private-size check requires macOS")
    volume = (
        subprocess.run(
            ["df", "-k", str(tmp_path)], check=True, capture_output=True, text=True, timeout=30
        )
        .stdout.splitlines()[-1]
        .split()[0]
    )
    result = subprocess.run(
        ["diskutil", "info", "-plist", volume], check=True, capture_output=True, timeout=30
    )
    filesystem = plistlib.loads(result.stdout)["FilesystemType"]
    if str(filesystem).casefold() != "apfs":
        pytest.skip(f"tmp_path filesystem is {filesystem or 'unknown'}, not APFS")
    context = _context(tmp_path)
    source = tmp_path / "source"
    clone = tmp_path / "clone"
    source.write_bytes(os.urandom(10 * 1024 * 1024))
    assert msa_delete.measure_private_size(source).bytes == 10_485_760
    subprocess.run(
        ["cp", "-c", str(source), str(clone)], check=True, capture_output=True, timeout=30
    )
    assert msa_delete.measure_private_size(source).bytes == 0
    assert msa_delete.measure_private_size(clone).bytes == 0
    target_list = tmp_path / "targets"
    target_list.write_text(f"{source}\n{clone}\n", encoding="utf-8")
    output = io.StringIO()
    assert (
        msa_delete.main(["--from-list", str(target_list)], runtime=context.runtime(), stdout=output)
        == 0
    )
    assert "邏輯大小合計 20.0 MiB" in output.getvalue()
    assert "APFS 私有大小合計 0 B" in output.getvalue()

    folder = tmp_path / "folder"
    folder.mkdir()
    item = folder / "item"
    item.write_bytes(b"data")
    os.link(item, folder / "hardlink")
    (folder / "symlink").symlink_to(source)

    def fake_private_size(path: str | os.PathLike[str]) -> int:
        assert not Path(path).is_symlink()
        return 7

    monkeypatch.setattr(msa_delete, "private_size_for_path", fake_private_size)
    assert msa_delete.measure_private_size(folder).bytes == 7
    assert msa_delete.measure_private_size(folder / "symlink").bytes == 0


def test_batch_rechecks_target_that_becomes_protected_after_preview(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    stage_folder = context.repo / ".task-data" / "_scratch" / "late-protection-stage"
    stage_folder.mkdir(parents=True)
    target = stage_folder / "stage.sqlite"
    target.write_text("keep", encoding="utf-8")
    marker = stage_folder / "MERGE_PENDING.json"
    target_list = tmp_path / "targets.txt"
    target_list.write_text(f"{target}\n", encoding="utf-8")
    output = io.StringIO()

    class ProtectingInput(FakeInput):
        def readline(self, size: int = -1) -> str:
            marker.write_text('{"status":"MERGE_PENDING"}\n', encoding="utf-8")
            return "y\n"

    status = msa_delete.main(
        ["--execute", "--from-list", str(target_list)],
        runtime=context.runtime(),
        stdin=ProtectingInput("y\n", interactive=True),
        stdout=output,
    )

    assert status == 0
    assert target.read_text(encoding="utf-8") == "keep"
    assert f"含待合併暫存庫：{marker.resolve()}" in output.getvalue()
    assert [record["result"] for record in _log_records(context)] == [
        "PREVIEW_ONLY",
        "BLOCKED_ON_RECHECK",
    ]


def test_batch_skips_worktree_with_recent_head_after_list_creation(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "candidate-worktree")
    _age_pushed_worktree(context, worktree)
    target_list = tmp_path / "targets.txt"
    target_list.write_text(f"{worktree}\n", encoding="utf-8")
    gitdir = Path(_git(worktree, "rev-parse", "--path-format=absolute", "--git-dir"))
    head_path = gitdir / "HEAD"
    output = io.StringIO()

    class StalingInput(FakeInput):
        def readline(self, size: int = -1) -> str:
            changed_ns = time.time_ns() + 1_000_000_000
            os.utime(head_path, ns=(changed_ns, changed_ns))
            return "y\n"

    status = msa_delete.main(
        ["--execute", "--from-list", str(target_list)],
        runtime=context.runtime(),
        stdin=StalingInput("y\n", interactive=True),
        stdout=output,
    )

    assert status == 0
    assert worktree.is_dir()
    assert "worktree 近期使用，保留" in output.getvalue()
    assert [record["result"] for record in _log_records(context)] == [
        "PREVIEW_ONLY",
        "BLOCKED_ON_RECHECK",
    ]


def test_batch_does_not_skip_when_only_index_mtime_is_recent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "index-only-worktree")
    _age_pushed_worktree(context, worktree)
    target_list = tmp_path / "targets.txt"
    target_list.write_text(f"{worktree}\n", encoding="utf-8")
    index_path = Path(
        _git(
            worktree,
            "rev-parse",
            "--path-format=absolute",
            "--git-path",
            "index",
        )
    )
    output = io.StringIO()
    executed: list[str] = []

    class IndexTouchingInput(FakeInput):
        def readline(self, size: int = -1) -> str:
            changed_ns = time.time_ns() + 1_000_000_000
            os.utime(index_path, ns=(changed_ns, changed_ns))
            return "y\n"

    def fake_execute(
        _manager: msa_delete.DeleteManager, decision: msa_delete.Decision
    ) -> tuple[str, str]:
        executed.append(decision.target)
        return "MOVED_TO_TRASH", "synthetic fixture action"

    monkeypatch.setattr(msa_delete.DeleteManager, "_execute", fake_execute)
    status = msa_delete.main(
        ["--execute", "--from-list", str(target_list)],
        runtime=context.runtime(),
        stdin=IndexTouchingInput("y\n", interactive=True),
        stdout=output,
    )

    assert status == 0
    assert worktree.is_dir()
    assert executed == [str(worktree)]
    assert "worktree 近期使用，保留" not in output.getvalue()
    assert [record["result"] for record in _log_records(context)] == [
        "PREVIEW_ONLY",
        "MOVED_TO_TRASH",
    ]


@pytest.mark.parametrize("signal", ["head", "logs_head", "commit", "file", "conversation"])
def test_recent_use_assessment_covers_each_signal(tmp_path: Path, signal: str) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / f"recent-{signal}")
    now_ns = time.time_ns() + 2 * 24 * 60 * 60 * 1_000_000_000
    head_path, logs_head_path = _age_recency_inputs(worktree, now_ns)
    recent_ns = now_ns - 2 * 60 * 60 * 1_000_000_000

    if signal == "head":
        _set_mtime(head_path, recent_ns)
    elif signal == "logs_head":
        assert logs_head_path.exists()
        _set_mtime(logs_head_path, recent_ns)
    elif signal == "commit":
        environment = {
            **os.environ,
            "GIT_AUTHOR_DATE": f"@{recent_ns // 1_000_000_000}",
            "GIT_COMMITTER_DATE": f"@{recent_ns // 1_000_000_000}",
        }
        committed = subprocess.run(
            ["git", "commit", "--allow-empty", "-m", "recent commit"],
            cwd=worktree,
            env=environment,
            capture_output=True,
            text=True,
            check=False,
        )
        assert committed.returncode == 0, committed.stderr
        _set_mtime(head_path, now_ns - 3 * 24 * 60 * 60 * 1_000_000_000)
        if logs_head_path.exists():
            _set_mtime(logs_head_path, now_ns - 3 * 24 * 60 * 60 * 1_000_000_000)
    elif signal == "file":
        recent_file = worktree / "recent-file.txt"
        recent_file.write_text("recent\n", encoding="utf-8")
        _set_mtime(recent_file, recent_ns)
    else:
        _write_codex_session(context, cwd=worktree, now_ns=now_ns, mtime_ns=recent_ns)

    assessment = msa_delete.assess_recent_use(context.manager(), str(worktree), now_ns=now_ns)

    assert assessment.applicable
    assert assessment.recent
    assert assessment.error is None
    expected_signal = {
        "head": "(a)",
        "logs_head": "(a)",
        "commit": "(b)",
        "file": "(c)",
        "conversation": "(d)",
    }[signal]
    assert expected_signal in assessment.reason


def test_recent_use_scan_stops_after_first_recent_worktree_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    worktree = tmp_path / "recent-file-worktree"
    worktree.mkdir()
    recent_file = worktree / "recent-file.txt"
    recent_file.write_text("recent\n", encoding="utf-8")
    now_ns = 4_000_000_000_000_000_000
    _set_mtime(recent_file, now_ns - 2 * 60 * 60 * 1_000_000_000)

    def one_recent_file_then_fail(
        root: str | os.PathLike[str], onerror: Callable[[OSError], None] | None = None
    ) -> Generator[tuple[str, list[str], list[str]]]:
        assert Path(root) == worktree
        yield str(worktree), [], [recent_file.name]
        raise AssertionError("recent-use scan continued past a sufficient block")

    monkeypatch.setattr(msa_delete.os, "walk", one_recent_file_then_fail)
    assessment = msa_delete.assess_recent_use(context.manager(), str(worktree), now_ns=now_ns)

    assert assessment.recent
    assert "(c)" in assessment.reason
    assert assessment.error is None


def test_recent_conversation_content_path_does_not_mark_target_recent(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "mentioned-worktree")
    now_ns = time.time_ns() + 2 * 24 * 60 * 60 * 1_000_000_000
    _age_recency_inputs(worktree, now_ns)
    _write_codex_session(
        context,
        cwd=context.home,
        now_ns=now_ns,
        mentioned_path=worktree,
    )

    assessment = msa_delete.assess_recent_use(context.manager(), str(worktree), now_ns=now_ns)

    assert assessment.applicable
    assert not assessment.recent
    assert assessment.error is None


@pytest.mark.parametrize("use_child_directory", [False, True])
def test_recent_conversation_working_directory_matches_target_or_descendant(
    tmp_path: Path, use_child_directory: bool
) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "cwd-worktree")
    now_ns = time.time_ns() + 2 * 24 * 60 * 60 * 1_000_000_000
    _age_recency_inputs(worktree, now_ns)
    cwd = worktree / "nested" if use_child_directory else worktree
    cwd.mkdir(exist_ok=True)
    _write_codex_session(context, cwd=cwd, now_ns=now_ns)

    assessment = msa_delete.assess_recent_use(context.manager(), str(worktree), now_ns=now_ns)

    assert assessment.applicable
    assert assessment.recent
    assert "(d)" in assessment.reason
    assert assessment.error is None


def test_recent_claude_session_reads_each_cwd_field(tmp_path: Path) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "claude-cwd-worktree")
    now_ns = time.time_ns() + 2 * 24 * 60 * 60 * 1_000_000_000
    _age_recency_inputs(worktree, now_ns)
    _write_claude_session(
        context,
        now_ns=now_ns,
        records=[
            {"cwd": str(context.home), "text": str(worktree)},
            {"cwd": str(worktree / "nested"), "text": "unrelated"},
        ],
    )

    assessment = msa_delete.assess_recent_use(context.manager(), str(worktree), now_ns=now_ns)

    assert assessment.recent
    assert "(d)" in assessment.reason
    assert assessment.error is None


def test_conversation_file_older_than_48_hours_does_not_mark_target_recent(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "old-session-worktree")
    now_ns = time.time_ns() + 2 * 24 * 60 * 60 * 1_000_000_000
    _age_recency_inputs(worktree, now_ns)
    _write_codex_session(
        context,
        cwd=worktree,
        now_ns=now_ns,
        mtime_ns=now_ns - 49 * 60 * 60 * 1_000_000_000,
    )

    assessment = msa_delete.assess_recent_use(context.manager(), str(worktree), now_ns=now_ns)

    assert not assessment.recent
    assert assessment.error is None


def test_cleanup_conversation_does_not_mark_other_paths_recent(tmp_path: Path) -> None:
    context = _context(tmp_path)
    cleanup_worktree = _new_pushed_worktree(
        context, tmp_path / "cleanup-worktree", branch="cleanup"
    )
    other_worktree = _new_pushed_worktree(context, tmp_path / "other-worktree", branch="other")
    now_ns = time.time_ns() + 2 * 24 * 60 * 60 * 1_000_000_000
    _age_recency_inputs(cleanup_worktree, now_ns)
    _age_recency_inputs(other_worktree, now_ns)
    _write_codex_session(
        context,
        cwd=cleanup_worktree,
        now_ns=now_ns,
        mentioned_path=other_worktree,
    )

    cleanup_assessment = msa_delete.assess_recent_use(
        context.manager(), str(cleanup_worktree), now_ns=now_ns
    )
    other_assessment = msa_delete.assess_recent_use(
        context.manager(), str(other_worktree), now_ns=now_ns
    )

    assert cleanup_assessment.recent
    assert "(d)" in cleanup_assessment.reason
    assert not other_assessment.recent
    assert other_assessment.error is None


def test_recent_use_assessment_ignores_recent_index_mtime(tmp_path: Path) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "index-only-recent")
    now_ns = time.time_ns() + 2 * 24 * 60 * 60 * 1_000_000_000
    _age_recency_inputs(worktree, now_ns)
    index_path = Path(
        _git(
            worktree,
            "rev-parse",
            "--path-format=absolute",
            "--git-path",
            "index",
        )
    )
    _set_mtime(index_path, now_ns - 2 * 60 * 60 * 1_000_000_000)

    assessment = msa_delete.assess_recent_use(context.manager(), str(worktree), now_ns=now_ns)

    assert assessment.applicable
    assert not assessment.recent
    assert assessment.error is None


def test_single_target_preview_blocks_recent_worktree(tmp_path: Path) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "single-recent-worktree")
    decision = context.manager().evaluate(str(worktree))

    assert not decision.allowed
    assert "worktree 近期使用，保留" in decision.reason


def test_cached_recent_use_short_circuits_protection_scans(tmp_path: Path) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "cached-recent-worktree")
    manager = context.manager()
    assessment = msa_delete.assess_recent_use(manager, str(worktree))
    manager.cache_recent_use_assessment(str(worktree), assessment)

    decision = manager.evaluate(str(worktree))

    assert not decision.allowed
    assert "worktree 近期使用，保留" in decision.reason
    assert not any(call[0] in {"gh", "crontab"} for call in context.external.calls)


def test_batch_uses_one_confirmation_for_all_allowed_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    targets = [tmp_path / "first.txt", tmp_path / "second.txt"]
    for target in targets:
        target.write_text("keep", encoding="utf-8")
    target_list = tmp_path / "targets.txt"
    target_list.write_text("".join(f"{target}\n" for target in targets), encoding="utf-8")
    output = io.StringIO()
    executed: list[str] = []

    def fake_execute(
        _manager: msa_delete.DeleteManager, decision: msa_delete.Decision
    ) -> tuple[str, str]:
        executed.append(decision.target)
        return "MOVED_TO_TRASH", "synthetic fixture action"

    class CountingInput(FakeInput):
        calls = 0

        def readline(self, size: int = -1) -> str:
            self.calls += 1
            return "y\n"

    monkeypatch.setattr(msa_delete.DeleteManager, "_execute", fake_execute)
    input_stream = CountingInput("y\n", interactive=True)
    status = msa_delete.main(
        ["--execute", "--from-list", str(target_list)],
        runtime=context.runtime(),
        stdin=input_stream,
        stdout=output,
    )

    assert status == 0
    assert input_stream.calls == 1
    assert executed == [str(target) for target in targets]
    assert all(target.read_text(encoding="utf-8") == "keep" for target in targets)
    assert [record["result"] for record in _log_records(context)] == [
        "PREVIEW_ONLY",
        "PREVIEW_ONLY",
        "MOVED_TO_TRASH",
        "MOVED_TO_TRASH",
    ]


def test_preview_batch_cached_decisions_match_uncached_and_scan_once(tmp_path: Path) -> None:
    fixed, product, launch, cron, allowed = (
        tmp_path / name for name in ("fixed", "product", "launch", "cron", "allowed")
    )
    for item in (fixed, product, launch, cron, allowed):
        item.write_text("synthetic", encoding="utf-8")
    context = _context(tmp_path, product_source=f"path = {str(product)!r}\n")
    _write_fixed_path(context, fixed)
    agents = context.home / "Library/LaunchAgents"
    agents.mkdir(parents=True)
    with (agents / "test.plist").open("wb") as handle:
        plistlib.dump({"Label": "com.example.test", "Program": str(launch)}, handle)
    context.external.crontab_text = f"* * * * * {cron}\n"
    tree = tmp_path / "dirty-worktree"
    _git(context.repo, "worktree", "add", "-b", "dirty", str(tree), "main")
    (tree / "untracked").write_text("dirty", encoding="utf-8")
    targets = [allowed, fixed, product, launch, cron, tree]

    expected = [context.manager().evaluate(str(item)) for item in targets]
    context.external.calls.clear()
    manager = context.manager()
    manager._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]
    actual = [manager.evaluate(str(item)) for item in targets]

    assert actual == expected
    assert actual[0].allowed
    assert all(not decision.allowed for decision in actual[1:])
    assert sum("grep" in call for call in context.external.calls) == 2
    assert sum("worktree" in call and "list" in call for call in context.external.calls) == 1


def test_preview_batch_protection_index_matches_uncached_alias_decisions(
    tmp_path: Path,
) -> None:
    fixed_root = tmp_path / "fixed"
    fixed_root.mkdir()
    fixed_file = fixed_root / "exact.db"
    fixed_file.write_text("synthetic", encoding="utf-8")
    fixed_alias = tmp_path / "fixed-alias"
    fixed_alias.symlink_to(fixed_root, target_is_directory=True)

    container = tmp_path / "scratch-container"
    container.mkdir()
    container_child = container / "allowed-child"
    container_child.write_text("synthetic", encoding="utf-8")

    nested_root = tmp_path / "nested"
    nested_root.mkdir()
    nested_protection = nested_root / "protected.db"
    nested_protection.write_text("synthetic", encoding="utf-8")

    snapshot = msa_delete.ProtectionSnapshot(
        paths=[
            msa_delete.ProtectedPath(fixed_file, "fixed path"),
            msa_delete.ProtectedPath(container, "container", container=True),
            msa_delete.ProtectedPath(nested_protection, "nested path"),
        ]
    )
    manager = _context(tmp_path).manager()
    manager._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]
    candidates = [
        fixed_file,
        fixed_root,
        fixed_root / "other.db",
        fixed_alias / "exact.db",
        fixed_alias / "other.db",
        container,
        container_child,
        tmp_path,
        nested_root,
        nested_protection,
        tmp_path / "unrelated.db",
    ]

    for candidate in candidates:
        assert manager._protected_overlap(  # pyright: ignore[reportPrivateUsage]
            candidate, snapshot
        ) == msa_delete.protected_overlap(candidate, snapshot)


def test_batch_protection_index_preserves_first_match_and_path_components(
    tmp_path: Path,
) -> None:
    protected_root = tmp_path / "protected"
    protected_root.mkdir()
    nested_protected = protected_root / "nested" / "exact.db"
    nested_protected.parent.mkdir()
    nested_protected.write_text("synthetic", encoding="utf-8")
    sibling_root = tmp_path / "protected-neighbor"
    sibling_root.mkdir()

    first = msa_delete.ProtectedPath(protected_root, "first", container=True)
    later = msa_delete.ProtectedPath(nested_protected, "later")
    snapshot = msa_delete.ProtectionSnapshot(paths=[first, later])
    manager = _context(tmp_path).manager()
    manager._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]

    assert (
        manager._protected_overlap(  # pyright: ignore[reportPrivateUsage]
            tmp_path, snapshot
        )
        == first
    )
    assert (
        manager._protected_overlap(  # pyright: ignore[reportPrivateUsage]
            nested_protected.parent / "child", snapshot
        )
        is None
    )
    assert (
        manager._protected_overlap(  # pyright: ignore[reportPrivateUsage]
            sibling_root / "nested" / "exact.db", snapshot
        )
        is None
    )


def test_execute_batch_rechecks_symlink_target_after_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    target = tmp_path / "target-link"
    unprotected = tmp_path / "unprotected"
    protected = tmp_path / "protected"
    target_list = tmp_path / "targets"
    for item in (unprotected, protected):
        item.write_text("synthetic", encoding="utf-8")
    target.symlink_to(unprotected)
    target_list.write_text(f"{target}\n", encoding="utf-8")
    _write_fixed_path(context, protected)
    executed: list[str] = []

    class ReplaceLinkOnConfirm(FakeInput):
        def readline(self, size: int = -1) -> str:
            target.unlink()
            target.symlink_to(protected)
            return "y\n"

    def fake_execute(
        _manager: msa_delete.DeleteManager, decision: msa_delete.Decision
    ) -> tuple[str, str]:
        executed.append(decision.target)
        return "MOVED_TO_TRASH", "synthetic fixture action"

    monkeypatch.setattr(msa_delete.DeleteManager, "_execute", fake_execute)
    output = io.StringIO()
    status = msa_delete.main(
        ["--execute", "--from-list", str(target_list)],
        runtime=context.runtime(),
        stdin=ReplaceLinkOnConfirm("y\n", interactive=True),
        stdout=output,
    )

    assert status == 0
    assert executed == []
    assert "目標與保護項重疊" in output.getvalue()
    assert [record["result"] for record in _log_records(context)] == [
        "PREVIEW_ONLY",
        "BLOCKED_ON_RECHECK",
    ]


def test_execute_batch_rechecks_each_target_after_protection_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    first, second = tmp_path / "first.txt", tmp_path / "second.txt"
    first.write_text("keep", encoding="utf-8")
    second.write_text("keep", encoding="utf-8")
    target_list = tmp_path / "targets.txt"
    target_list.write_text(f"{first}\n{second}\n", encoding="utf-8")
    executed: list[str] = []

    def fake_execute(
        _manager: msa_delete.DeleteManager, decision: msa_delete.Decision
    ) -> tuple[str, str]:
        executed.append(decision.target)
        if decision.path == first:
            _write_fixed_path(context, second)
        return "MOVED_TO_TRASH", "synthetic fixture action"

    monkeypatch.setattr(msa_delete.DeleteManager, "_execute", fake_execute)
    output = io.StringIO()
    status = msa_delete.main(
        ["--execute", "--from-list", str(target_list)],
        runtime=context.runtime(),
        stdin=FakeInput("y\n", interactive=True),
        stdout=output,
    )

    assert status == 0
    assert executed == [str(first)]
    assert first.read_text(encoding="utf-8") == "keep"
    assert second.read_text(encoding="utf-8") == "keep"
    assert "tools/protected_paths.txt" in output.getvalue()
    assert [record["result"] for record in _log_records(context)] == [
        "PREVIEW_ONLY",
        "PREVIEW_ONLY",
        "MOVED_TO_TRASH",
        "BLOCKED_ON_RECHECK",
    ]


def test_execute_rechecks_running_worktree_process_after_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    worktree = _new_pushed_worktree(context, tmp_path / "process-worktree")
    started: list[subprocess.Popen[str]] = []
    executed: list[str] = []

    class StartProcessOnConfirm(FakeInput):
        def readline(self, size: int = -1) -> str:
            process = subprocess.Popen(
                [sys.executable, "-c", "import time; time.sleep(30)"],
                cwd=worktree,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                text=True,
            )
            started.append(process)
            time.sleep(0.2)
            return "y\n"

    def fake_execute(
        _manager: msa_delete.DeleteManager, decision: msa_delete.Decision
    ) -> tuple[str, str]:
        executed.append(decision.target)
        return "WORKTREE_REMOVED", "unexpected fixture execution"

    def no_recent_use(
        _manager: msa_delete.DeleteManager, _target: str, *, cached_only: bool = False
    ) -> None:
        del _manager, _target, cached_only

    monkeypatch.setattr(msa_delete, "_recent_use_block", no_recent_use)
    monkeypatch.setattr(msa_delete.DeleteManager, "_execute", fake_execute)
    output = io.StringIO()
    try:
        status = context.manager().run(
            str(worktree),
            execute=True,
            stdin=StartProcessOnConfirm("y\n", interactive=True),
            stdout=output,
        )
    finally:
        for process in started:
            process.terminate()
            process.wait(timeout=5)

    assert status == 1
    assert executed == []
    assert "工作樹有執行中的程序" in output.getvalue()
    assert f"PID {started[0].pid}" in output.getvalue()


def test_batch_preview_reuses_one_process_inventory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    first = tmp_path / "first-worktree"
    second = tmp_path / "second-worktree"
    manager = context.manager()
    manager._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]
    manager._batch_worktree_entries = [  # pyright: ignore[reportPrivateUsage]
        {"worktree": str(first)},
        {"worktree": str(second)},
    ]
    calls: list[tuple[Path, ...]] = []

    def scan(
        roots: tuple[Path, ...],
    ) -> dict[Path, list[msa_delete.msa_update_main.ProcessAssessment]]:
        calls.append(tuple(roots))
        return {root.resolve(): [] for root in roots}

    monkeypatch.setattr(msa_delete.msa_update_main, "inspect_processes_by_checkout", scan)

    assert manager._processes_using_worktree(first) == []  # pyright: ignore[reportPrivateUsage]
    assert manager._processes_using_worktree(second) == []  # pyright: ignore[reportPrivateUsage]
    assert calls == [(first, second)]


def test_batch_process_lookup_uses_cached_resolved_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _context(tmp_path).manager()
    manager._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]
    lexical = tmp_path / "linked-worktree"
    resolved = tmp_path / "actual-worktree"
    assessment = msa_delete.msa_update_main.ProcessAssessment(
        42, "python", "不明", "test process"
    )
    manager._batch_path_aliases[lexical] = {lexical, resolved}  # pyright: ignore[reportPrivateUsage]
    manager._worktree_process_assessments = {  # pyright: ignore[reportPrivateUsage]
        resolved: [assessment]
    }

    def fail_if_resolved(_path: Path, strict: bool = False) -> Path:
        raise AssertionError(f"unexpected resolve call (strict={strict})")

    monkeypatch.setattr(Path, "resolve", fail_if_resolved)

    assert manager._processes_using_worktree(lexical) == [assessment]  # pyright: ignore[reportPrivateUsage]


def test_batch_path_aliases_reuse_only_within_one_snapshot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _context(tmp_path).manager()
    target = tmp_path / "candidate-worktree"
    calls: list[Path] = []

    def path_aliases(path: Path) -> set[Path]:
        calls.append(path)
        return {path}

    monkeypatch.setattr(msa_delete, "_path_aliases", path_aliases)
    manager._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]

    first = manager._aliases_for_batch_path(target)  # pyright: ignore[reportPrivateUsage]
    second = manager._aliases_for_batch_path(target)  # pyright: ignore[reportPrivateUsage]

    assert first == second == {target}
    assert calls == [target]
    assert manager._aliases_overlap(  # pyright: ignore[reportPrivateUsage]
        target, target / "nested"
    )
    assert not manager._aliases_overlap(  # pyright: ignore[reportPrivateUsage]
        target, tmp_path / "sibling"
    )
    assert manager._same_path_for_batch(  # pyright: ignore[reportPrivateUsage]
        target, target
    )
    assert not manager._same_path_for_batch(  # pyright: ignore[reportPrivateUsage]
        target, target / "nested"
    )
    assert calls == [target, target / "nested", tmp_path / "sibling"]

    manager._reset_batch_snapshot()  # pyright: ignore[reportPrivateUsage]
    manager._aliases_for_batch_path(target)  # pyright: ignore[reportPrivateUsage]
    assert calls == [target, target / "nested", tmp_path / "sibling", target]

    manager._batch_cache_enabled = False  # pyright: ignore[reportPrivateUsage]
    manager._aliases_for_batch_path(target)  # pyright: ignore[reportPrivateUsage]
    manager._aliases_for_batch_path(target)  # pyright: ignore[reportPrivateUsage]
    assert calls == [
        target,
        target / "nested",
        tmp_path / "sibling",
        target,
        target,
        target,
    ]


def test_batch_worktree_overlap_index_keeps_parent_child_and_alias_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _context(tmp_path).manager()
    manager._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]
    parent = tmp_path / "parent"
    child = parent / "child"
    sibling = tmp_path / "sibling"
    linked_parent = tmp_path / "linked-parent"

    def aliases(path: Path) -> set[Path]:
        return {path, parent} if path == linked_parent else {path}

    monkeypatch.setattr(msa_delete, "_path_aliases", aliases)
    entries = [
        {"worktree": str(parent)},
        {"worktree": str(child)},
        {"worktree": str(sibling)},
    ]

    nested_matches = manager._batch_worktree_overlap_indices(  # pyright: ignore[reportPrivateUsage]
        entries,
        manager._aliases_for_batch_path(child / "nested"),  # pyright: ignore[reportPrivateUsage]
    )
    alias_matches = manager._batch_worktree_overlap_indices(  # pyright: ignore[reportPrivateUsage]
        entries,
        manager._aliases_for_batch_path(linked_parent),  # pyright: ignore[reportPrivateUsage]
    )

    assert nested_matches == [0, 1]
    assert alias_matches == [0, 1]

    manager._reset_batch_snapshot()  # pyright: ignore[reportPrivateUsage]
    assert manager._batch_worktree_alias_index is None  # pyright: ignore[reportPrivateUsage]


def test_reclaim_hint_size_uses_du_apparent_size_on_macos(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _context(tmp_path).manager()
    calls: list[tuple[list[str], Path | None, int | None]] = []

    def run_command(
        argv: list[str], *, cwd: Path | None = None, timeout: int | None = None
    ) -> subprocess.CompletedProcess[str]:
        calls.append((argv, cwd, timeout))
        return subprocess.CompletedProcess(argv, 0, "17\t/preview/worktree\n", "")

    monkeypatch.setattr(msa_delete.sys, "platform", "darwin")
    monkeypatch.setattr(manager, "command_runner", run_command)

    result = manager._measure_reclaim_hint_size(  # pyright: ignore[reportPrivateUsage]
        tmp_path / "worktree"
    )

    assert result == (17 * 1024, None, None)
    assert calls == [(["du", "-A", "-k", "-s", str(tmp_path / "worktree")], tmp_path, 30)]


def test_batch_path_alias_resolution_does_not_serialize_distinct_paths(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _context(tmp_path).manager()
    manager._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]
    first_path = tmp_path / "first-worktree"
    second_path = tmp_path / "second-worktree"
    both_resolving = threading.Barrier(2)

    def path_aliases(path: Path) -> set[Path]:
        both_resolving.wait(timeout=5)
        return {path}

    monkeypatch.setattr(msa_delete, "_path_aliases", path_aliases)
    with ThreadPoolExecutor(max_workers=2) as executor:
        first = executor.submit(
            manager._aliases_for_batch_path, first_path  # pyright: ignore[reportPrivateUsage]
        )
        second = executor.submit(
            manager._aliases_for_batch_path, second_path  # pyright: ignore[reportPrivateUsage]
        )
        assert first.result(timeout=6) == {first_path}
        assert second.result(timeout=6) == {second_path}


def test_batch_container_reference_reuses_main_checkout_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _context(tmp_path).manager()
    main_checkout = tmp_path / "primary"
    main_aliases = {main_checkout}
    external_root = tmp_path / ".worktrees" / "primary"
    scratch_root = main_checkout / ".task-data" / "_scratch"
    calls: list[Path] = []

    def path_aliases(path: Path) -> set[Path]:
        calls.append(path)
        return {path}

    monkeypatch.setattr(msa_delete, "_path_aliases", path_aliases)
    manager._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]

    assert manager._is_container_reference_for_batch(  # pyright: ignore[reportPrivateUsage]
        scratch_root, main_aliases
    )
    assert manager._is_container_reference_for_batch(  # pyright: ignore[reportPrivateUsage]
        scratch_root, main_aliases
    )
    assert manager._is_container_reference_for_batch(  # pyright: ignore[reportPrivateUsage]
        external_root, main_aliases
    )
    assert not manager._is_container_reference_for_batch(  # pyright: ignore[reportPrivateUsage]
        scratch_root / "task", main_aliases
    )
    assert manager._is_container_reference_for_batch(  # pyright: ignore[reportPrivateUsage]
        tmp_path / ".task-data", main_aliases
    )
    assert calls == [external_root, scratch_root, scratch_root / "task"]


def test_batch_snapshot_expires_and_scan_error_blocks_every_target(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    targets = [tmp_path / "one", tmp_path / "two"]
    for item in targets:
        item.write_text("synthetic", encoding="utf-8")
    manager = context.manager()
    manager._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]
    clock = [1000.0]
    monkeypatch.setattr(msa_delete.time, "monotonic", lambda: clock[0])

    assert manager.evaluate(str(targets[0])).allowed
    context.external.crontab_error = "synthetic scan failure"
    assert manager.evaluate(str(targets[1])).allowed
    clock[0] += msa_delete.PROTECTION_SNAPSHOT_MAX_AGE_SECONDS
    decisions = [manager.evaluate(str(item)) for item in targets]
    assert all(
        not decision.allowed and "synthetic scan failure" in decision.reason
        for decision in decisions
    )
    assert sum(call == ["crontab", "-l"] for call in context.external.calls) == 2


def test_batch_rebuilds_protections_after_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    target = tmp_path / "target"
    target.write_text("synthetic", encoding="utf-8")
    target_list = tmp_path / "targets"
    target_list.write_text(f"{target}\n", encoding="utf-8")
    executed: list[str] = []

    class ChangeOnConfirm(FakeInput):
        def readline(self, size: int = -1) -> str:
            context.external.crontab_text = f"* * * * * {target}\n"
            (context.repo / "src/lottolab/product.py").write_text(
                f'PRODUCT_PATH = "{target}"\n', encoding="utf-8"
            )
            return "y\n"

    def fake_execute(
        _manager: msa_delete.DeleteManager, decision: msa_delete.Decision
    ) -> tuple[str, str]:
        executed.append(decision.target)
        return "MOVED_TO_TRASH", "synthetic"

    monkeypatch.setattr(msa_delete.DeleteManager, "_execute", fake_execute)
    result = msa_delete.main(
        ["--execute", "--from-list", str(target_list)],
        runtime=context.runtime(),
        stdin=ChangeOnConfirm("y\n", interactive=True),
        stdout=io.StringIO(),
    )
    assert result == 0
    assert not executed
    assert [record["result"] for record in _log_records(context)] == [
        "PREVIEW_ONLY",
        "BLOCKED_ON_RECHECK",
    ]
    assert sum(
        "grep" in call and "--no-index" in call for call in context.external.calls
    ) == 2


def test_batch_stops_after_unexpected_error_and_lists_uncompleted_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    targets = [tmp_path / "first.txt", tmp_path / "second.txt"]
    for target in targets:
        target.write_text("keep", encoding="utf-8")
    target_list = tmp_path / "targets.txt"
    target_list.write_text("".join(f"{target}\n" for target in targets), encoding="utf-8")
    output = io.StringIO()

    def fail_execute(
        _manager: msa_delete.DeleteManager, _decision: msa_delete.Decision
    ) -> tuple[str, str]:
        raise OSError("synthetic failure")

    monkeypatch.setattr(msa_delete.DeleteManager, "_execute", fail_execute)
    status = msa_delete.main(
        ["--execute", "--from-list", str(target_list)],
        runtime=context.runtime(),
        stdin=FakeInput("y\n", interactive=True),
        stdout=output,
    )

    assert status == 2
    assert all(target.read_text(encoding="utf-8") == "keep" for target in targets)
    assert "已完成項目（0）" in output.getvalue()
    assert "未完成項目（2）" in output.getvalue()
    assert [record["result"] for record in _log_records(context)] == [
        "PREVIEW_ONLY",
        "PREVIEW_ONLY",
        "EXECUTION_FAILED",
    ]


def test_batch_execute_rejects_noninteractive_stdin(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target = tmp_path / "must-remain.txt"
    target.write_text("keep", encoding="utf-8")
    target_list = tmp_path / "targets.txt"
    target_list.write_text(f"{target}\n", encoding="utf-8")
    output = io.StringIO()

    status = msa_delete.main(
        ["--execute", "--from-list", str(target_list)],
        runtime=context.runtime(),
        stdin=FakeInput("y\n", interactive=False),
        stdout=output,
    )

    assert status == 1
    assert target.read_text(encoding="utf-8") == "keep"
    assert not context.trash.exists()
    assert "stdin 不是互動終端" in output.getvalue()
    assert [record["result"] for record in _log_records(context)] == [
        "PREVIEW_ONLY",
        "BLOCKED",
    ]


def test_batch_skips_comments_blank_lines_and_duplicate_paths(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target = tmp_path / "one-target.txt"
    target.write_text("keep", encoding="utf-8")
    target_list = tmp_path / "targets.txt"
    target_list.write_text(
        f"\n  # ignored comment\n{target}\n{target}\n",
        encoding="utf-8",
    )
    output = io.StringIO()

    status = msa_delete.main(
        ["--from-list", str(target_list)],
        runtime=context.runtime(),
        stdout=output,
    )

    assert status == 0
    assert "批次預覽：1 個唯一項目" in output.getvalue()
    assert "總數 1，允許 1，擋下 0" in output.getvalue()
    assert len(_log_records(context)) == 1


def test_batch_rejects_relative_target_paths(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target_list = tmp_path / "targets.txt"
    target_list.write_text("relative-target.txt\n", encoding="utf-8")
    output = io.StringIO()

    status = msa_delete.main(
        ["--from-list", str(target_list)],
        runtime=context.runtime(),
        stdout=output,
    )

    assert status == 2
    assert "不是絕對路徑" in output.getvalue()
    assert not context.log_root.exists()


def _merge_pending_fixture(
    context: Context, *, nested_marker: bool = False
) -> tuple[Path, Path, Path]:
    scratch_root = (context.main_checkout or context.repo) / ".task-data" / "_scratch"
    stage_folder = scratch_root / "pending-stage"
    marker_parent = stage_folder / "nested" if nested_marker else stage_folder
    marker_parent.mkdir(parents=True, exist_ok=True)
    stage_db = stage_folder / "stage.sqlite"
    stage_db.write_bytes(b"synthetic stage database")
    marker = marker_parent / "MERGE_PENDING.json"
    marker.write_text(
        json.dumps(
            {
                "status": "MERGE_PENDING",
                "db_path": str(stage_db),
                "db_sha256": hashlib.sha256(stage_db.read_bytes()).hexdigest(),
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return stage_folder, marker, stage_db


def _managed_merge_pending_fixture(
    context: Context,
    *,
    include_holder: bool = True,
    clone_folder: Path | None = None,
) -> tuple[Path, Path, Path, Path]:
    stage_folder, marker, stage_db = _merge_pending_fixture(context)
    destination = clone_folder or stage_folder
    destination.mkdir(parents=True, exist_ok=True)

    source_db = context.repo / "source.sqlite3"
    with sqlite3.connect(source_db) as connection:
        connection.execute("CREATE TABLE source_data (value INTEGER NOT NULL)")
        connection.execute("INSERT INTO source_data VALUES (1)")

    clone = destination / "managed-clone.sqlite3"
    clone.write_bytes(source_db.read_bytes())
    created_at = _HOLDER_TEST_NOW
    unchanged_mtime_ns = int((created_at - timedelta(minutes=1)).timestamp() * 1_000_000_000)
    os.utime(clone, ns=(unchanged_mtime_ns, unchanged_mtime_ns))

    if include_holder:
        version = msa_delete.msa_scratch_clone_guard._sqlite_header_version(  # pyright: ignore[reportPrivateUsage]
            clone
        )
        record: dict[str, object] = {
            "holder": "released-merge-test",
            "created_at": created_at.isoformat(),
            "released_at": created_at.isoformat(),
            "source_path": str(source_db),
            "pid": 2_000_000_000,
            "source_change_counter": version[0],
            "source_page_count": version[1],
            "source_size_bytes": version[2],
        }
        Path(f"{clone}.holder.json").write_text(json.dumps(record), encoding="utf-8")
    return stage_folder, marker, stage_db, clone


def _pytest_temp_fixture(
    context: Context,
    tmp_path: Path,
    *,
    name: str = "msa-pytest.A1b2C3",
    temp_root: Path | None = None,
    target_parent: Path | None = None,
    marker_directories: tuple[str, ...] = (
        "11/test_explicit_root_controls_sc0/canonical-project/.task-data/_scratch/canonical",
    ),
) -> Path:
    system_temp = temp_root or tmp_path / "darwin-system-temp"
    system_temp.mkdir(parents=True, exist_ok=True)
    context.external.getconf_temp_directory = str(system_temp)
    parent = target_parent or system_temp
    folder = parent / name
    folder.mkdir(parents=True)
    for marker_directory in marker_directories:
        marker_parent = folder / marker_directory
        marker_parent.mkdir(parents=True)
        (marker_parent / "MERGE_PENDING.json").write_text(
            '{"status":"MERGE_PENDING"}\n', encoding="utf-8"
        )
    return folder


def _configure_pytest_temp_lsof(
    context: Context,
    monkeypatch: pytest.MonkeyPatch,
    *,
    stdout: str = "",
    stderr: str = "",
    returncode: int = 1,
) -> None:
    context.external.lsof_stdout = stdout
    context.external.lsof_stderr = stderr
    context.external.lsof_returncode = returncode

    def fake_which(command: str) -> str | None:
        return "/fake/bin/lsof" if command == "lsof" else None

    monkeypatch.setattr(
        msa_delete.shutil,
        "which",
        fake_which,
    )


def test_pytest_temp_merge_pending_all_safe_conditions_allow_and_report_size(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    folder = _pytest_temp_fixture(context, tmp_path)
    _age_merge_pending_folder(folder)
    _configure_pytest_temp_lsof(context, monkeypatch)
    output = io.StringIO()

    status = context.manager().run(str(folder), stdout=output)

    expected_size = sum(path.stat().st_size for path in folder.rglob("*") if path.is_file())
    assert status == 0, output.getvalue()
    assert "安全判斷：允許" in output.getvalue()
    assert f"大小：{expected_size} B" in output.getvalue()


def test_pytest_temp_merge_pending_keeps_real_scratch_stage_blocked(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    target, marker, _stage_db = _merge_pending_fixture(context)

    decision = context.manager().evaluate(str(target))

    assert not decision.allowed
    assert decision.reason == f"含待合併暫存庫：{marker.resolve()}"
    assert not any(Path(call[0]).name == "lsof" for call in context.external.calls)


def test_pytest_temp_merge_pending_same_name_outside_system_temp_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    system_temp = tmp_path / "darwin-system-temp"
    outside = tmp_path / "outside"
    folder = _pytest_temp_fixture(context, tmp_path, temp_root=system_temp, target_parent=outside)
    _configure_pytest_temp_lsof(context, monkeypatch)

    decision = context.manager().evaluate(str(folder))

    assert not decision.allowed
    assert "不是 DARWIN_USER_TEMP_DIR 的直接子資料夾" in decision.reason


def test_pytest_temp_merge_pending_requires_every_marker_under_test_subfolder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    folder = _pytest_temp_fixture(
        context,
        tmp_path,
        marker_directories=(
            "11/test_explicit_root_controls_sc0/canonical-project/.task-data/_scratch/canonical",
            "11/fixture_data/canonical-project/.task-data/_scratch/canonical",
        ),
    )
    _configure_pytest_temp_lsof(context, monkeypatch)

    decision = context.manager().evaluate(str(folder))

    assert not decision.allowed
    assert "待合併標記不在 test_ 子資料夾內" in decision.reason
    assert "fixture_data" in decision.reason


def test_pytest_temp_merge_pending_open_file_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    folder = _pytest_temp_fixture(context, tmp_path)
    _configure_pytest_temp_lsof(
        context,
        monkeypatch,
        stdout=(
            "COMMAND PID USER FD TYPE DEVICE SIZE/OFF NODE NAME\n"
            "python 123 user 3r REG 1 4 5 /tmp/file\n"
        ),
        returncode=0,
    )

    decision = context.manager().evaluate(str(folder))

    assert not decision.allowed
    assert "lsof 發現資料夾內有開啟中的檔案" in decision.reason


def test_pytest_temp_merge_pending_name_must_match_six_alphanumeric_suffix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    folder = _pytest_temp_fixture(context, tmp_path, name="msa-pytest.bad")
    _configure_pytest_temp_lsof(context, monkeypatch)

    decision = context.manager().evaluate(str(folder))

    assert not decision.allowed
    assert "資料夾名稱不符合" in decision.reason


def test_pytest_temp_merge_pending_lsof_failure_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    folder = _pytest_temp_fixture(context, tmp_path)
    _configure_pytest_temp_lsof(
        context, monkeypatch, stderr="lsof: permission denied", returncode=2
    )

    decision = context.manager().evaluate(str(folder))

    assert not decision.allowed
    assert "lsof 無法完整檢查資料夾" in decision.reason


def _age_merge_pending_folder(folder: Path) -> None:
    old_ns = time.time_ns() - 3 * 24 * 60 * 60 * 1_000_000_000
    for current, directories, filenames in os.walk(folder):
        current_path = Path(current)
        for filename in filenames:
            _set_mtime(current_path / filename, old_ns)
        for directory in directories:
            _set_mtime(current_path / directory, old_ns)
        _set_mtime(current_path, old_ns)


def _write_merge_pending_audit(
    context: Context,
    marker: Path,
    stage_db: Path,
    *,
    entry_overrides: dict[str, object] | None = None,
    top_overrides: dict[str, object] | None = None,
    omit_entry_field: str | None = None,
    omit_top_field: str | None = None,
) -> Path:
    formal_db = context.repo / "formal.db"
    formal_db.write_bytes(b"synthetic formal database")
    generated_at = "2026-12-10T12:00:00+08:00"
    generated_at_ns = int(datetime.fromisoformat(generated_at).timestamp() * 1_000_000_000)
    os.utime(formal_db, ns=(generated_at_ns, generated_at_ns))
    entry: dict[str, object] = {
        "merge_pending_json": str(marker.resolve()),
        "stage_db": str(stage_db.resolve()),
        "stage_db_sha256": hashlib.sha256(stage_db.read_bytes()).hexdigest(),
        "stage_cells": 2,
        "cells_found_in_formal": 2,
        "all_cells_in_formal": True,
    }
    entry.update(entry_overrides or {})
    if omit_entry_field:
        entry.pop(omit_entry_field, None)
    payload: dict[str, object] = {
        "format_version": 1,
        "formal_db": str(formal_db.resolve()),
        "formal_db_sha256": hashlib.sha256(formal_db.read_bytes()).hexdigest(),
        "generated_at": generated_at,
        "entries": [entry],
    }
    payload.update(top_overrides or {})
    if omit_top_field:
        payload.pop(omit_top_field, None)
    payload = json.loads(json.dumps(payload))
    audit_path = (
        (context.main_checkout or context.repo)
        / ".task-data"
        / "_scratch"
        / "merge_pending_audit"
        / "merged_verified.json"
    )
    audit_path.parent.mkdir(parents=True, exist_ok=True)
    audit_path.write_text(json.dumps(payload), encoding="utf-8")
    return audit_path


def test_merge_pending_below_target_blocks_preview(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target, marker, _stage_db = _merge_pending_fixture(context, nested_marker=True)

    decision = context.manager().evaluate(str(target))

    assert not decision.allowed
    assert decision.reason == f"含待合併暫存庫：{marker.resolve()}"


def test_merge_pending_ancestor_blocks_stage_database_target(tmp_path: Path) -> None:
    context = _context(tmp_path)
    _stage_folder, marker, stage_db = _merge_pending_fixture(context)

    decision = context.manager().evaluate(str(stage_db))

    assert not decision.allowed
    assert decision.reason == f"含待合併暫存庫：{marker.resolve()}"


def test_merge_pending_blocks_managed_clone_when_marker_points_at_itself(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    _stage_folder, marker, _stage_db, clone = _managed_merge_pending_fixture(context)
    marker.write_text(
        json.dumps(
            {
                "status": "MERGE_PENDING",
                "db_path": str(clone),
                "db_sha256": hashlib.sha256(clone.read_bytes()).hexdigest(),
            }
        ),
        encoding="utf-8",
    )

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed
    assert "含待合併暫存庫" in decision.reason


def test_merge_pending_directory_remains_blocked_with_managed_clone(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    stage_folder, marker, _stage_db, _clone = _managed_merge_pending_fixture(context)

    decision = context.manager().evaluate(str(stage_folder))

    assert not decision.allowed
    assert str(decision.reason).startswith(f"含待合併暫存庫：{marker.resolve()}")


def test_merge_pending_blocks_clone_without_holder_record(tmp_path: Path) -> None:
    context = _context(tmp_path)
    _stage_folder, marker, _stage_db, clone = _managed_merge_pending_fixture(
        context, include_holder=False
    )

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed
    assert decision.reason == f"含待合併暫存庫：{marker.resolve()}"


def test_merge_pending_blocks_changed_managed_clone(tmp_path: Path) -> None:
    context = _context(tmp_path)
    _stage_folder, marker, _stage_db, clone = _managed_merge_pending_fixture(context)
    clone.write_bytes(clone.read_bytes() + b"changed")

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed
    assert str(decision.reason).startswith(f"含待合併暫存庫：{marker.resolve()}")


def test_merge_pending_blocks_unreadable_marker_for_managed_clone(tmp_path: Path) -> None:
    context = _context(tmp_path)
    _stage_folder, marker, _stage_db, clone = _managed_merge_pending_fixture(context)
    marker.write_text("{broken", encoding="utf-8")

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed
    assert "含待合併暫存庫" in decision.reason


def test_merge_pending_marker_itself_remains_blocked(tmp_path: Path) -> None:
    context = _context(tmp_path)
    _stage_folder, marker, _stage_db = _merge_pending_fixture(context)

    decision = context.manager().evaluate(str(marker))

    assert not decision.allowed
    assert "含待合併暫存庫" in decision.reason


def test_merge_pending_ancestor_marker_does_not_allow_managed_clone(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    stage_folder = (context.main_checkout or context.repo) / ".task-data/_scratch/pending-stage"
    nested_folder = stage_folder / "nested"
    _stage_folder, marker, _stage_db, clone = _managed_merge_pending_fixture(
        context, clone_folder=nested_folder
    )

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed
    assert str(decision.reason).startswith(f"含待合併暫存庫：{marker.resolve()}")


def test_merge_pending_scan_error_keeps_managed_clone_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    _stage_folder, marker, _stage_db, clone = _managed_merge_pending_fixture(context)

    def incomplete_scan(
        _target: Path, _scratch_root: Path, *, stop_after_first: bool
    ) -> tuple[list[Path], str]:
        del stop_after_first
        return [marker], "synthetic incomplete scan"

    monkeypatch.setattr(msa_delete, "_find_merge_pending_markers", incomplete_scan)

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed
    assert "含待合併暫存庫" in decision.reason


def test_merge_pending_blocks_managed_clone_with_invalid_holder_record(tmp_path: Path) -> None:
    context = _context(tmp_path)
    _stage_folder, _marker, _stage_db, clone = _managed_merge_pending_fixture(context)
    Path(f"{clone}.holder.json").write_text("{broken", encoding="utf-8")

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed


def test_merge_pending_blocks_managed_clone_with_sqlite_sidecar(tmp_path: Path) -> None:
    context = _context(tmp_path)
    _stage_folder, marker, _stage_db, clone = _managed_merge_pending_fixture(context)
    Path(f"{clone}-wal").write_bytes(b"pending write")

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed
    assert str(decision.reason).startswith(f"含待合併暫存庫：{marker.resolve()}")


def test_merge_pending_blocks_managed_clone_with_changed_header_and_original_mtime(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    _stage_folder, marker, _stage_db, clone = _managed_merge_pending_fixture(context)
    original = clone.stat()
    content = bytearray(clone.read_bytes())
    content[27] ^= 1
    clone.write_bytes(content)
    os.utime(clone, ns=(original.st_atime_ns, original.st_mtime_ns))

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed
    assert str(decision.reason).startswith(f"含待合併暫存庫：{marker.resolve()}")


def test_merge_pending_blocks_managed_clone_with_changed_mtime_and_original_header(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    _stage_folder, marker, _stage_db, clone = _managed_merge_pending_fixture(context)
    original_mtime_ns = clone.stat().st_mtime_ns
    content = bytearray(clone.read_bytes())
    content[-1] ^= 1
    clone.write_bytes(content)
    changed_mtime_ns = int((_HOLDER_TEST_NOW + timedelta(seconds=2)).timestamp() * 1_000_000_000)
    os.utime(clone, ns=(changed_mtime_ns, changed_mtime_ns))
    assert clone.stat().st_mtime_ns != original_mtime_ns

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed
    assert str(decision.reason).startswith(f"含待合併暫存庫：{marker.resolve()}")


def test_merge_pending_blocks_managed_clone_when_holder_source_is_target(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    _stage_folder, marker, _stage_db, clone = _managed_merge_pending_fixture(context)
    holder_path = Path(f"{clone}.holder.json")
    record = json.loads(json.dumps(json.loads(holder_path.read_text(encoding="utf-8"))))
    record["source_path"] = str(clone)
    holder_path.write_text(json.dumps(record), encoding="utf-8")

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed
    assert str(decision.reason).startswith(f"含待合併暫存庫：{marker.resolve()}")


def test_merge_pending_blocks_managed_clone_when_holder_source_aliases_target(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    _stage_folder, marker, _stage_db, clone = _managed_merge_pending_fixture(context)
    source_alias = clone.with_name("source-alias.sqlite3")
    source_alias.symlink_to(clone)
    holder_path = Path(f"{clone}.holder.json")
    record = json.loads(json.dumps(json.loads(holder_path.read_text(encoding="utf-8"))))
    record["source_path"] = str(source_alias)
    holder_path.write_text(json.dumps(record), encoding="utf-8")

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed
    assert str(decision.reason).startswith(f"含待合併暫存庫：{marker.resolve()}")


def test_merge_pending_blocks_managed_clone_when_holder_changes_during_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    _stage_folder, marker, _stage_db, clone = _managed_merge_pending_fixture(context)
    holder_path = Path(f"{clone}.holder.json")
    original_shape_check = msa_delete.msa_scratch_clone_guard._clone_shape_issue  # pyright: ignore[reportPrivateUsage]

    def mutate_holder(path: Path) -> str | None:
        record = json.loads(json.dumps(json.loads(holder_path.read_text(encoding="utf-8"))))
        record["holder"] = "changed during check"
        holder_path.write_text(json.dumps(record), encoding="utf-8")
        return original_shape_check(path)

    monkeypatch.setattr(msa_delete.msa_scratch_clone_guard, "_clone_shape_issue", mutate_holder)

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed
    assert str(decision.reason).startswith(f"含待合併暫存庫：{marker.resolve()}")


def test_merge_pending_blocks_managed_clone_when_target_changes_during_check(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    _stage_folder, marker, _stage_db, clone = _managed_merge_pending_fixture(context)
    original_header_check = msa_delete.msa_scratch_clone_guard._sqlite_header_version  # pyright: ignore[reportPrivateUsage]
    original_mtime_ns = clone.stat().st_mtime_ns

    def mutate_target(path: Path) -> tuple[int, int, int]:
        version = original_header_check(path)
        content = bytearray(clone.read_bytes())
        content[-1] ^= 1
        clone.write_bytes(content)
        os.utime(clone, ns=(original_mtime_ns, original_mtime_ns))
        return version

    monkeypatch.setattr(msa_delete.msa_scratch_clone_guard, "_sqlite_header_version", mutate_target)

    decision = context.manager().evaluate(str(clone))

    assert not decision.allowed
    assert str(decision.reason).startswith(f"含待合併暫存庫：{marker.resolve()}")


def test_matching_merge_pending_audit_preserves_original_delete_decision(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    stage_folder, marker, stage_db = _merge_pending_fixture(context)
    _write_merge_pending_audit(context, marker, stage_db)
    _age_merge_pending_folder(stage_folder)

    decision = context.manager().evaluate(str(stage_folder))

    assert decision.allowed
    assert decision.action == "trash_directory"
    assert decision.reason == (
        "保護清單、產品程式路徑、LaunchAgents、crontab 與 worktree 狀態"
        "均已檢查，沒有重疊；將移到 Trash。"
    )


def test_stale_merge_pending_audit_blocks_and_names_marker(tmp_path: Path) -> None:
    context = _context(tmp_path)
    stage_folder, marker, stage_db = _merge_pending_fixture(context)
    audit_path = _write_merge_pending_audit(context, marker, stage_db)
    audit_payload = json.loads(audit_path.read_text(encoding="utf-8"))
    generated_at = datetime.fromisoformat(audit_payload["generated_at"])
    formal_db = Path(audit_payload["formal_db"])
    formal_db.write_bytes(b"updated synthetic formal database")
    updated_ns = int(generated_at.timestamp() * 1_000_000_000) + 1_000_000_000
    os.utime(formal_db, ns=(updated_ns, updated_ns))
    _age_merge_pending_folder(stage_folder)

    decision = context.manager().evaluate(str(stage_folder))
    generated_ns = int(generated_at.timestamp() * 1_000_000_000)

    assert not decision.allowed
    assert str(marker.resolve()) in decision.reason
    assert formal_db.stat().st_mtime_ns > generated_ns


def test_merge_pending_changelog_matches_stage_hash_without_audit(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    stage_folder, marker, stage_db = _merge_pending_fixture(context)
    changelog = context.repo / "data" / "databases" / "MERGE_CHANGELOG.jsonl"
    changelog.parent.mkdir(parents=True)
    stage_sha256 = hashlib.sha256(stage_db.read_bytes()).hexdigest()
    changelog.write_text(json.dumps({"stage_sha256": stage_sha256}) + "\n", encoding="utf-8")
    _age_merge_pending_folder(stage_folder)

    decision = context.manager().evaluate(str(stage_folder))

    assert decision.allowed
    assert decision.action == "trash_directory"
    assert marker.is_file()


@pytest.mark.parametrize(
    "entry_overrides",
    [
        pytest.param({"stage_db_sha256": "0" * 64}, id="hash-mismatch"),
        pytest.param({"all_cells_in_formal": False}, id="not-all-cells"),
        pytest.param({"cells_found_in_formal": 1}, id="count-mismatch"),
        pytest.param({"stage_cells": 0, "cells_found_in_formal": 0}, id="zero-count"),
    ],
)
def test_merge_pending_audit_rejects_unverified_entries(
    tmp_path: Path,
    entry_overrides: dict[str, object],
) -> None:
    context = _context(tmp_path)
    stage_folder, marker, stage_db = _merge_pending_fixture(context)
    _write_merge_pending_audit(context, marker, stage_db, entry_overrides=entry_overrides)

    decision = context.manager().evaluate(str(stage_folder))

    assert not decision.allowed
    assert decision.reason == f"含待合併暫存庫：{marker.resolve()}"


@pytest.mark.parametrize(
    "audit_problem",
    [
        pytest.param("missing", id="missing"),
        pytest.param("invalid-json", id="invalid-json"),
        pytest.param("wrong-version", id="wrong-version"),
        pytest.param("missing-top-field", id="missing-top-field"),
        pytest.param("missing-entry-field", id="missing-entry-field"),
    ],
)
def test_merge_pending_audit_blocks_when_manifest_is_unavailable_or_invalid(
    tmp_path: Path, audit_problem: str
) -> None:
    context = _context(tmp_path)
    stage_folder, marker, stage_db = _merge_pending_fixture(context)
    audit_path = (
        context.repo / ".task-data" / "_scratch" / "merge_pending_audit" / "merged_verified.json"
    )
    if audit_problem == "invalid-json":
        audit_path.parent.mkdir(parents=True, exist_ok=True)
        audit_path.write_text("{broken", encoding="utf-8")
    elif audit_problem == "wrong-version":
        _write_merge_pending_audit(context, marker, stage_db, top_overrides={"format_version": 2})
    elif audit_problem == "missing-top-field":
        _write_merge_pending_audit(context, marker, stage_db, omit_top_field="entries")
    elif audit_problem == "missing-entry-field":
        _write_merge_pending_audit(
            context,
            marker,
            stage_db,
            omit_entry_field="cells_found_in_formal",
        )

    decision = context.manager().evaluate(str(stage_folder))

    assert not decision.allowed
    assert decision.reason == f"含待合併暫存庫：{marker.resolve()}"


def test_merge_pending_blocks_execute_without_moving_target(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target, marker, _stage_db = _merge_pending_fixture(context)
    output = io.StringIO()

    status = context.manager().run(
        str(target),
        execute=True,
        stdin=FakeInput("y\n", interactive=True),
        stdout=output,
    )

    assert status == 1
    assert target.is_dir()
    assert not context.trash.exists()
    assert f"含待合併暫存庫：{marker.resolve()}" in output.getvalue()
    assert _log_records(context)[0]["result"] == "BLOCKED"


def test_merge_pending_is_rechecked_before_single_target_execute(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    scratch_root = context.repo / ".task-data" / "_scratch"
    stage_folder = scratch_root / "late-pending-stage"
    stage_folder.mkdir(parents=True)
    target = stage_folder / "stage.sqlite"
    target.write_bytes(b"keep")
    _age_merge_pending_folder(stage_folder)
    marker = stage_folder / "MERGE_PENDING.json"
    output = io.StringIO()

    class MarkingInput(FakeInput):
        def readline(self, size: int = -1) -> str:
            marker.write_text('{"status":"MERGE_PENDING"}\n', encoding="utf-8")
            return super().readline(size)

    status = context.manager().run(
        str(target),
        execute=True,
        stdin=MarkingInput("y\n", interactive=True),
        stdout=output,
    )

    assert status == 1
    assert target.read_bytes() == b"keep"
    assert not context.trash.exists()
    assert f"含待合併暫存庫：{marker.resolve()}" in output.getvalue()
    assert [record["result"] for record in _log_records(context)] == ["BLOCKED_ON_RECHECK"]


def test_target_without_merge_pending_keeps_original_decision(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    target = tmp_path / "ordinary-folder"
    target.mkdir()
    (target / "value.txt").write_text("ordinary", encoding="utf-8")
    _age_merge_pending_folder(target)

    decision = context.manager().evaluate(str(target))

    assert decision.allowed
    assert decision.action == "trash_directory"
    assert decision.reason == (
        "保護清單、產品程式路徑、LaunchAgents、crontab 與 worktree 狀態"
        "均已檢查，沒有重疊；將移到 Trash。"
    )


def test_path_parse_cache_uses_exact_bytes_source_and_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    manager = context.manager()
    parser = msa_delete._paths_in_text  # pyright: ignore[reportPrivateUsage]
    parse_calls: list[tuple[str, Path]] = []

    def count_parse(text: str, home: Path) -> list[Path]:
        parse_calls.append((text, home))
        return parser(text, home)

    monkeypatch.setattr(msa_delete, "_paths_in_text", count_parse)
    first_raw = b'CONFIG = "/tmp/synthetic-one"'
    first = manager._cached_path_references(  # pyright: ignore[reportPrivateUsage]
        "product:origin/main", first_raw
    )
    same = manager._cached_path_references(  # pyright: ignore[reportPrivateUsage]
        "product:origin/main", first_raw
    )
    assert same == first
    assert len(parse_calls) == 1
    assert manager._path_parse_cache_hits == 1  # pyright: ignore[reportPrivateUsage]

    manager._cached_path_references(  # pyright: ignore[reportPrivateUsage]
        "launchd-string", first_raw
    )
    changed_raw = b'CONFIG = "/tmp/synthetic-two"'
    changed = manager._cached_path_references(  # pyright: ignore[reportPrivateUsage]
        "product:origin/main", changed_raw
    )
    assert changed != first
    assert len(parse_calls) == 3

    truncated_raw = first_raw[:-2]
    truncated = manager._cached_path_references(  # pyright: ignore[reportPrivateUsage]
        "product:origin/main", truncated_raw
    )
    assert truncated != first
    assert len(parse_calls) == 4

    other_home = tmp_path / "other-home"
    other_home.mkdir()
    tilde_raw = b"~/synthetic-tool"
    original_home_paths = manager._cached_path_references(  # pyright: ignore[reportPrivateUsage]
        "crontab-line", tilde_raw
    )
    assert context.home / "synthetic-tool" in original_home_paths
    manager.runtime = replace(manager.runtime, home=other_home)
    other_home_paths = manager._cached_path_references(  # pyright: ignore[reportPrivateUsage]
        "crontab-line", tilde_raw
    )
    assert other_home / "synthetic-tool" in other_home_paths
    assert other_home_paths != original_home_paths
    assert len(parse_calls) == 6


def test_path_parse_cache_does_not_store_errors_or_oversized_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _context(tmp_path).manager()
    with pytest.raises(UnicodeDecodeError):
        manager._cached_path_references(  # pyright: ignore[reportPrivateUsage]
            "crontab-line", b"\xff"
        )
    with pytest.raises(UnicodeDecodeError):
        manager._cached_path_references(  # pyright: ignore[reportPrivateUsage]
            "crontab-line", b"\xff"
        )
    assert manager._path_parse_cache_misses == 2  # pyright: ignore[reportPrivateUsage]
    assert not manager._path_parse_cache  # pyright: ignore[reportPrivateUsage]

    calls = 0
    parser = msa_delete._paths_in_text  # pyright: ignore[reportPrivateUsage]

    def count_parse(text: str, home: Path) -> list[Path]:
        nonlocal calls
        calls += 1
        return parser(text, home)

    monkeypatch.setattr(msa_delete, "_paths_in_text", count_parse)
    oversized_limit = msa_delete._PARSE_CACHE_MAX_INPUT_BYTES  # pyright: ignore[reportPrivateUsage]
    oversized = b"x" * (oversized_limit + 1)
    manager._cached_path_references(  # pyright: ignore[reportPrivateUsage]
        "launchd-string", oversized
    )
    manager._cached_path_references(  # pyright: ignore[reportPrivateUsage]
        "launchd-string", oversized
    )
    assert calls == 2
    assert manager._path_parse_cache_bypasses == 2  # pyright: ignore[reportPrivateUsage]
    assert not manager._path_parse_cache  # pyright: ignore[reportPrivateUsage]

    monkeypatch.setattr(msa_delete, "_PARSE_CACHE_MAX_TOTAL_BYTES", 1)
    small_input = b"/tmp/result-exceeds-byte-budget"
    manager._cached_path_references(  # pyright: ignore[reportPrivateUsage]
        "launchd-string", small_input
    )
    manager._cached_path_references(  # pyright: ignore[reportPrivateUsage]
        "launchd-string", small_input
    )
    assert calls == 4
    assert manager._path_parse_cache_bypasses == 4  # pyright: ignore[reportPrivateUsage]
    assert not manager._path_parse_cache  # pyright: ignore[reportPrivateUsage]


def test_path_parse_cache_is_bounded_and_evicts_oldest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    manager = _context(tmp_path).manager()
    parser = msa_delete._paths_in_text  # pyright: ignore[reportPrivateUsage]
    calls = 0

    def count_parse(text: str, home: Path) -> list[Path]:
        nonlocal calls
        calls += 1
        return parser(text, home)

    monkeypatch.setattr(msa_delete, "_paths_in_text", count_parse)
    count = msa_delete._PARSE_CACHE_MAX_ENTRIES + 20  # pyright: ignore[reportPrivateUsage]
    inputs = [f"/tmp/synthetic-{index:03d}".encode() for index in range(count)]
    for raw in inputs:
        manager._cached_path_references(  # pyright: ignore[reportPrivateUsage]
            "product:worktree", raw
        )

    assert len(manager._path_parse_cache) == msa_delete._PARSE_CACHE_MAX_ENTRIES  # pyright: ignore[reportPrivateUsage]
    assert manager._path_parse_cache_bytes <= msa_delete._PARSE_CACHE_MAX_TOTAL_BYTES  # pyright: ignore[reportPrivateUsage]
    assert calls == count
    manager._cached_path_references(  # pyright: ignore[reportPrivateUsage]
        "product:worktree", inputs[0]
    )
    assert calls == count + 1


def test_failed_crontab_read_does_not_seed_the_parse_cache(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    manager = context.manager()
    context.external.crontab_error = "synthetic scan failure"

    with pytest.raises(RuntimeError, match="synthetic scan failure"):
        manager._crontab_references()  # pyright: ignore[reportPrivateUsage]
    assert not manager._path_parse_cache  # pyright: ignore[reportPrivateUsage]

    context.external.crontab_error = None
    expected = tmp_path / "fresh-protected"
    context.external.crontab_text = f"* * * * * {expected}\n"
    paths = manager._crontab_references()  # pyright: ignore[reportPrivateUsage]
    assert any(item.path == expected for item in paths)
    assert sum(call == ["crontab", "-l"] for call in context.external.calls) == 2
    assert manager._path_parse_cache_misses == 1  # pyright: ignore[reportPrivateUsage]


def test_crontab_source_is_fresh_even_when_parser_cache_is_warm(
    tmp_path: Path,
) -> None:
    context = _context(tmp_path)
    manager = context.manager()
    first = tmp_path / "first-protected"
    second = tmp_path / "second-protected"
    context.external.crontab_text = f"* * * * * {first}\n"
    first_paths = manager._crontab_references()  # pyright: ignore[reportPrivateUsage]
    context.external.crontab_text = f"* * * * * {second}\n"
    second_paths = manager._crontab_references()  # pyright: ignore[reportPrivateUsage]

    assert any(item.path == first for item in first_paths)
    assert any(item.path == second for item in second_paths)
    assert sum(call == ["crontab", "-l"] for call in context.external.calls) == 2
    assert manager._path_parse_cache_misses == 2  # pyright: ignore[reportPrivateUsage]


def _record_executions(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    executed: list[str] = []

    def fake_execute(
        _manager: msa_delete.DeleteManager, decision: msa_delete.Decision
    ) -> tuple[str, str]:
        executed.append(decision.target)
        return "MOVED_TO_TRASH", "synthetic fixture action"

    monkeypatch.setattr(msa_delete.DeleteManager, "_execute", fake_execute)
    return executed


def _publisher(context: Context, tmp_path: Path) -> Path:
    origin = _git(context.repo, "remote", "get-url", "origin")
    publisher = tmp_path / "publisher"
    _git(tmp_path, "clone", origin, str(publisher))
    _git(publisher, "config", "user.name", "MSA G2 test")
    _git(publisher, "config", "user.email", "msa-g2-test@example.invalid")
    return publisher


def _publish(publisher: Path, relative: str) -> None:
    with (publisher / relative).open("a", encoding="utf-8") as handle:
        handle.write("# advanced on main\n")
    _git(publisher, "add", relative)
    _git(publisher, "commit", "-m", f"advance {relative}")
    _git(publisher, "push", "origin", "main")


class _DuringConfirmation(FakeInput):
    def __init__(self, action: Callable[[], None]):
        super().__init__("y\n", interactive=True)
        self.action = action

    def readline(self, size: int = -1) -> str:
        self.action()
        return super().readline(size)


def _execute_with(context: Context, target: Path, action: Callable[[], None]) -> tuple[int, str]:
    output = io.StringIO()
    status = msa_delete.main(
        ["--execute", str(target)],
        runtime=context.runtime(),
        stdin=_DuringConfirmation(action),
        stdout=output,
    )
    return status, output.getvalue()


@pytest.mark.parametrize(
    "dependency",
    [
        "tools/msa_delete.py",
        "tools/msa_scratch_clone_guard.py",
        "tools/protected_paths.txt",
        "tools/msa_main_freshness.py",
    ],
)
def test_remote_dependency_advance_during_confirmation_cancels_batch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, dependency: str
) -> None:
    context = _context(tmp_path)
    publisher = _publisher(context, tmp_path)
    target = tmp_path / "dependency-target.txt"
    target.write_text("keep", encoding="utf-8")
    executed = _record_executions(monkeypatch)

    status, output = _execute_with(context, target, lambda: _publish(publisher, dependency))

    assert status != 0
    assert executed == []
    assert f"刪除工具的相依檔有變：{dependency}" in output
    assert _log_records(context)[-1]["result"] == "BLOCKED_ON_RECHECK"


@pytest.mark.parametrize(
    ("relative", "expected_status"),
    [("README.md", 0), ("tools/msa_scratch_clone_guard.py", 2)],
)
def test_checkout_already_behind_at_preview_is_judged_by_dependencies(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative: str, expected_status: int
) -> None:
    context = _context(tmp_path)
    _publish(_publisher(context, tmp_path), relative)
    target = tmp_path / "behind-target.txt"
    target.write_text("keep", encoding="utf-8")
    executed = _record_executions(monkeypatch)

    status, _ = _execute_with(context, target, lambda: None)

    assert status == expected_status
    assert executed == ([str(target)] if expected_status == 0 else [])


def test_behind_checkout_is_blocked_when_fetch_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    publisher = _publisher(context, tmp_path)
    target = tmp_path / "fetch-target.txt"
    target.write_text("keep", encoding="utf-8")
    executed = _record_executions(monkeypatch)

    def advance_then_lose_remote() -> None:
        _publish(publisher, "README.md")
        _git(context.repo, "fetch", "origin")
        _git(context.repo, "remote", "set-url", "origin", str(tmp_path / "missing.git"))

    status, output = _execute_with(context, target, advance_then_lose_remote)

    assert status != 0
    assert executed == []
    assert "git fetch origin 失敗，無法確認最新的 origin/main" in output


def test_behind_checkout_with_tracked_modification_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    publisher = _publisher(context, tmp_path)
    target = tmp_path / "dirty-target.txt"
    target.write_text("keep", encoding="utf-8")
    executed = _record_executions(monkeypatch)

    def advance_and_modify() -> None:
        _publish(publisher, "README.md")
        (context.repo / "src/lottolab/product.py").write_text("# edited\n", encoding="utf-8")

    status, output = _execute_with(context, target, advance_and_modify)

    assert status != 0
    assert executed == []
    assert "主 checkout 有已追蹤檔案的修改" in output


def test_dependency_fast_forward_followed_by_unrelated_advance_is_blocked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    publisher = _publisher(context, tmp_path)
    target = tmp_path / "mixed-target.txt"
    target.write_text("keep", encoding="utf-8")
    executed = _record_executions(monkeypatch)

    def fast_forward_then_advance() -> None:
        _publish(publisher, "tools/msa_main_freshness.py")
        _git(context.repo, "fetch", "origin")
        _git(context.repo, "merge", "--ff-only", "origin/main")
        _publish(publisher, "README.md")

    status, output = _execute_with(context, target, fast_forward_then_advance)

    assert status != 0
    assert executed == []
    assert "刪除工具的相依檔有變：tools/msa_main_freshness.py" in output


@pytest.mark.parametrize("change", ["open_pr", "uncommitted"])
def test_batch_skips_only_the_worktree_that_changed_after_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    context = _context(tmp_path)
    worktrees: list[Path] = []
    for name in ("first", "second"):
        worktree = _new_pushed_worktree(context, tmp_path / f"{name}-worktree", f"{name}-branch")
        _age_pushed_worktree(context, worktree)
        worktrees.append(worktree)
    publisher = _publisher(context, tmp_path)
    target_list = tmp_path / "targets.txt"
    target_list.write_text("".join(f"{path}\n" for path in worktrees), encoding="utf-8")
    executed = _record_executions(monkeypatch)

    def change_second() -> None:
        _publish(publisher, "README.md")
        if change == "open_pr":
            context.external.gh_rows = [{"headRefName": "second-branch"}]
        else:
            (worktrees[1] / "pushed.txt").write_text("edited\n", encoding="utf-8")

    output = io.StringIO()
    status = msa_delete.main(
        ["--execute", "--from-list", str(target_list)],
        runtime=context.runtime(),
        stdin=_DuringConfirmation(change_second),
        stdout=output,
    )

    assert status == 0, output.getvalue()
    assert executed == [str(worktrees[0])]
    assert "與刪除工具無關" in output.getvalue()
    assert _log_records(context)[-1]["result"] == "BLOCKED_ON_RECHECK"
