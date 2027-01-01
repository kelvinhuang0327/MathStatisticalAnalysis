"""Tests for the run guard CLI without touching repository scratch paths."""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path
from threading import Barrier
from types import ModuleType
from typing import Any, cast
from zoneinfo import ZoneInfo

import pytest
from tools import msa_run_guard as run_guard_module
from tools import msa_scratch_clone_guard

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tools" / "msa_run_guard.py"
TAIPEI = ZoneInfo("Asia/Taipei")
FIXED_NOW = datetime(2026, 12, 21, 12, 0, tzinfo=TAIPEI)
REAL_CLOCK_TESTS = {
    "test_output_written_after_terminal_record_blocks_takeover",
    "test_terminal_record_releases_a_recently_active_parent",
    "test_worktree_activity_after_the_terminal_record_blocks",
    "test_worktree_changes_made_before_the_terminal_record_do_not_block",
    "test_recent_worktree_delete_and_rename_activity_blocks_idle_takeover",
    "test_recent_deletion_blocks_when_the_directory_mtime_was_set_back",
    "test_deleted_file_idle_threshold_boundary",
    "test_deleted_worktree_file_older_than_idle_threshold_does_not_block",
}


@pytest.fixture(autouse=True)
def isolate_guard_root(
    monkeypatch: pytest.MonkeyPatch,
    request: pytest.FixtureRequest,
    tmp_path: Path,
) -> Path:
    root = tmp_path / "run-guard-root"
    monkeypatch.setenv("MSA_RUN_GUARD_ROOT", str(root))
    now = datetime.now(TAIPEI)
    test_time = os.environ.get("MSA_RUN_GUARD_TEST_TIME")
    test_name = str(cast(Any, request).node.name).split("[", 1)[0]
    if test_time is not None and test_name not in REAL_CLOCK_TESTS:
        hour, minute, second = (int(part) for part in test_time.split(":"))
        now = now.replace(hour=hour, minute=minute, second=second, microsecond=0)
    monkeypatch.setenv("MSA_RUN_GUARD_NOW", now.isoformat())
    monkeypatch.setenv("CODEX_SESSIONS_ROOT", str(tmp_path / "codex-sessions"))
    monkeypatch.delenv("MSA_RUN_GUARD_FREE_BYTES", raising=False)
    return root


def _run_guard(
    *arguments: str,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    if extra_env is not None:
        extra_values = dict(extra_env)
        preserve_parent_activity = extra_values.pop("TEST_PRESERVE_PARENT_ACTIVITY", None)
        environment.update(extra_values)
    else:
        preserve_parent_activity = None
    environment["GIT_CONFIG_GLOBAL"] = "/dev/null"
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    environment.setdefault("MSA_RUN_GUARD_FREE_BYTES", str(4 * 1024**3))
    if "--continue-of" in arguments and preserve_parent_activity is None:
        current = datetime.fromisoformat(environment["MSA_RUN_GUARD_NOW"])
        environment["MSA_RUN_GUARD_NOW"] = (current + timedelta(minutes=31)).isoformat()
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT), *arguments],
        cwd=ROOT,
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )


def _load_guard_module() -> Any:
    spec = importlib.util.spec_from_file_location("msa_run_guard_under_test", SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    ("reason", "next_step", "expected"),
    [
        ("正式庫匯入中斷，等匯入恢復", "完成 K1", True),  # noqa: RUF001
        ("K1 等待匯入完成", "匯入後再驗收", True),
        ("暫存匯入檔格式錯誤", "Owner 選擇是否修復", False),
        ("空間不足", "等 Owner 接上電源", False),
        ("測試失敗", "修好測試再驗收", False),
        ("等待正式庫狀態確認", "先查匯入狀態", True),
    ],
)
def test_waiting_for_import_requires_a_dependent_next_step(
    reason: str, next_step: str, expected: bool
) -> None:
    module = _load_guard_module()
    assert module._waiting_for_import(reason, next_step) is expected


def test_import_wait_limit_is_scoped_to_the_same_reason(
    tmp_path: Path,
) -> None:
    module = _load_guard_module()
    now = datetime(2026, 12, 29, 12, 0, tzinfo=TAIPEI)
    task = tmp_path / "task"
    task.mkdir()
    first = module._import_wait_started(task, now, "reason A")
    same = module._import_wait_started(task, now + timedelta(hours=7), "reason A")
    changed = module._import_wait_started(task, now + timedelta(hours=7), "reason B")
    assert first == same
    assert changed == now + timedelta(hours=7)


def test_import_wait_exception_only_applies_to_owner_stop_or_real_rule_conflict() -> None:
    module = _load_guard_module()
    assert module._owner_import_exception(
        "Owner confirms the Draft and Ready 狀態規則衝突", "Owner chooses PR state"
    )
    assert module._owner_import_exception(
        "formal import failed; Owner must choose recovery", "Owner decides rollback"
    )
    assert not module._owner_import_exception(
        "Owner must resolve interrupted import", "Owner chooses recovery or rollback"
    )


def test_finish_from_stdin_blocks_readable_import_wait_and_allows_rule_conflict(
    tmp_path: Path,
) -> None:
    repo = _launcher_repository(tmp_path / "stdin-formal-state")
    (repo / "tools" / "msa_formal_read_state.py").write_text(
        'print("STATE=READ_FORMAL")\nprint("EVIDENCE=synthetic fixture")\n',
        encoding="utf-8",
    )
    claimed = _run_guard_from_stdin(
        repo,
        "stdin-import-wait",
        "--goal",
        "stdin import wait test",
    )
    assert claimed.returncode == 0, claimed.stderr
    blocked = _run_guard_from_stdin(
        repo,
        "--finish",
        "stdin-import-wait",
        "--result",
        "1",
        "--outcome",
        "BLOCKED",
        "--reason",
        "匯入中斷，等匯入恢復後完成 K1",  # noqa: RUF001
        "--next",
        "完成 K1",
    )
    assert blocked.returncode == 4
    assert "STATE=READ_FORMAL" in blocked.stdout
    assert not list((repo / ".task-data" / "_scratch").glob("run-guard-*/stdin-import-wait/DONE"))

    allowed = _run_guard_from_stdin(
        repo,
        "--finish",
        "stdin-import-wait",
        "--result",
        "1",
        "--outcome",
        "BLOCKED",
        "--reason",
        "Owner confirms the Ready 狀態與 Draft 規則衝突",
        "--next",
        "Owner chooses the PR state",
        "--next-by",
        "owner",
    )
    assert allowed.returncode == 0, allowed.stderr

    stopped_claim = _run_guard_from_stdin(
        repo,
        "stdin-import-owner-stop",
        "--goal",
        "stdin import owner stop test",
    )
    assert stopped_claim.returncode == 0, stopped_claim.stderr
    stopped = _run_guard_from_stdin(
        repo,
        "--finish",
        "stdin-import-owner-stop",
        "--result",
        "1",
        "--outcome",
        "BLOCKED",
        "--reason",
        "Owner asked me to stop while waiting for import",
        "--next",
        "Owner requested stop",
        "--next-by",
        "owner",
    )
    assert stopped.returncode == 0, stopped.stderr


@pytest.mark.parametrize(
    ("scenario", "expected"),
    [
        ("valid", "wake"),
        ("zero", None),
        ("future", None),
        ("read-failure", None),
        ("timeout", None),
        ("non-macos", None),
    ],
)
def test_recent_wake_time_handles_platform_and_sysctl_results(
    monkeypatch: pytest.MonkeyPatch,
    scenario: str,
    expected: str | None,
) -> None:
    module = _load_guard_module()
    now = datetime(2026, 1, 1, 0, 30, tzinfo=TAIPEI)
    monkeypatch.setattr(module.sys, "platform", "linux" if scenario == "non-macos" else "darwin")
    wake_epoch = int(now.timestamp()) - 133
    stdout = {
        "valid": f"sec = {wake_epoch}, usec = 0\n",
        "zero": "sec = 0, usec = 0\n",
        "future": f"sec = {int(now.timestamp()) + 60}, usec = 0\n",
        "read-failure": "",
        "timeout": "",
        "non-macos": "",
    }[scenario]
    error: BaseException | None = {
        "read-failure": OSError("sysctl unavailable"),
        "timeout": subprocess.TimeoutExpired("/usr/sbin/sysctl", 2),
    }.get(scenario)

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        assert args == (["/usr/sbin/sysctl", "-n", "kern.waketime"],)
        assert kwargs["timeout"] == 2
        if error is not None:
            raise error
        return subprocess.CompletedProcess(
            ["/usr/sbin/sysctl", "-n", "kern.waketime"], 0, stdout, ""
        )

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    result = module._recent_wake_time(now)

    if expected == "wake":
        assert result == datetime.fromtimestamp(wake_epoch, tz=TAIPEI)
    else:
        assert result is None


@pytest.mark.parametrize(
    "scenario", ["zero", "future", "read-failure", "timeout", "non-macos"]
)
def test_unavailable_wake_time_preserves_continue_output_and_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    scenario: str,
) -> None:
    module = _load_guard_module()
    now = datetime(2026, 1, 1, 0, 30, tzinfo=TAIPEI)
    parent_path = tmp_path / "parent"
    parent_path.mkdir()
    monkeypatch.setenv("MSA_RUN_GUARD_ROOT", str(tmp_path / "guard"))
    monkeypatch.setenv("MSA_RUN_GUARD_NOW", now.isoformat())

    def active_identifier_paths(
        _code: str, _roots: list[Path], _scan: object | None = None
    ) -> list[Path]:
        return [parent_path]

    def entry_is_done(
        _path: Path, _roots: list[Path], _scan: object | None = None
    ) -> bool:
        return False

    def parent_activity(_path: Path, _root: Path, _now_epoch: float) -> tuple[float, bool]:
        return now.timestamp() - 10 * 60, False

    def parent_stopped_basis(
        _parent_path: Path, _parent_code: str, _current_root: Path, _now: datetime
    ) -> str | None:
        return None

    monkeypatch.setattr(module, "_active_identifier_paths", active_identifier_paths)
    monkeypatch.setattr(module, "_entry_is_done", entry_is_done)
    monkeypatch.setattr(
        module,
        "_parent_activity",
        parent_activity,
    )
    monkeypatch.setattr(module, "_parent_stopped_basis", parent_stopped_basis)
    monkeypatch.setattr(module.sys, "platform", "linux" if scenario == "non-macos" else "darwin")
    stdout = {
        "zero": "sec = 0, usec = 0\n",
        "future": f"sec = {int(now.timestamp()) + 60}, usec = 0\n",
        "read-failure": "",
        "timeout": "",
        "non-macos": "",
    }[scenario]
    error: BaseException | None = {
        "read-failure": OSError("sysctl unavailable"),
        "timeout": subprocess.TimeoutExpired("/usr/sbin/sysctl", 2),
    }.get(scenario)

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        if error is not None:
            raise error
        return subprocess.CompletedProcess(
            ["/usr/sbin/sysctl", "-n", "kern.waketime"], 0, stdout, ""
        )

    monkeypatch.setattr(module.subprocess, "run", fake_run)
    monkeypatch.setattr(
        module.sys,
        "argv",
        [
            "msa_run_guard.py",
            "child",
            "--continue-of",
            "parent",
            "--goal",
            "child target",
            "--check-only",
        ],
    )
    with pytest.raises(SystemExit) as exit_info:
        module.main()
    return_code = exit_info.value.code

    captured = capsys.readouterr()
    assert return_code == 3
    assert captured.out == f"PARENT_ACTIVE={parent_path} idle_minutes=10\n"
    assert captured.err == ""


def test_recent_wake_time_delays_parent_takeover_until_idle_window_passes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    module = _load_guard_module()
    wake_time = datetime(2026, 12, 23, 19, 37, 47, tzinfo=TAIPEI)
    last_activity = datetime(2026, 12, 23, 18, 39, tzinfo=TAIPEI)
    parent_path = tmp_path / "parent"

    def parent_activity(_path: Path, _root: Path, _now_epoch: float) -> tuple[float, bool]:
        return last_activity.timestamp(), False

    def no_wake_time(_now: datetime) -> datetime | None:
        return None

    def recent_wake_time(_now: datetime) -> datetime:
        return wake_time

    monkeypatch.setattr(
        module,
        "_parent_activity",
        parent_activity,
    )

    before = datetime(2026, 12, 23, 19, 40, tzinfo=TAIPEI)
    after = datetime(2026, 12, 23, 20, 8, tzinfo=TAIPEI)
    monkeypatch.setattr(module, "_recent_wake_time", no_wake_time)
    old_version_allows_takeover = module._parent_idle_block(parent_path, tmp_path, before) is None
    monkeypatch.setattr(module, "_recent_wake_time", recent_wake_time)
    blocked = module._parent_idle_block(parent_path, tmp_path, before)
    allowed = module._parent_idle_block(parent_path, tmp_path, after)

    assert old_version_allows_takeover is True
    assert blocked == (
        f"PARENT_ACTIVE={parent_path} idle_minutes=2\n"
        "PARENT_WAKE_ACTIVITY=last_activity_at=2026-12-23T18:39:00+08:00 "
        "wake_time=2026-12-23T19:37:47+08:00"
    )
    assert allowed is None


def test_parent_activity_after_wake_keeps_existing_block_output(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _load_guard_module()
    now = datetime(2026, 12, 23, 19, 40, tzinfo=TAIPEI)
    latest = datetime(2026, 12, 23, 19, 39, tzinfo=TAIPEI)
    wake = datetime(2026, 12, 23, 19, 37, 47, tzinfo=TAIPEI)
    parent_path = tmp_path / "parent"

    def parent_activity(_path: Path, _root: Path, _now_epoch: float) -> tuple[float, bool]:
        return latest.timestamp(), False

    def recent_wake_time(_current: datetime) -> datetime:
        return wake

    monkeypatch.setattr(
        module,
        "_parent_activity",
        parent_activity,
    )
    monkeypatch.setattr(module, "_recent_wake_time", recent_wake_time)

    assert module._parent_idle_block(parent_path, tmp_path, now) == (
        f"PARENT_ACTIVE={parent_path} idle_minutes=1"
    )


def _git(repo: Path, *arguments: str, env: dict[str, str] | None = None) -> str:
    environment = os.environ.copy()
    environment["GIT_CONFIG_GLOBAL"] = "/dev/null"
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    if env is not None:
        environment.update(env)
    result = subprocess.run(
        ["git", *arguments],
        cwd=repo,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _git_repo(path: Path) -> Path:
    path.mkdir()
    _git(path, "init", "--initial-branch=main")
    _git(path, "config", "user.name", "Guard Tests")
    _git(path, "config", "user.email", "guard-tests@example.invalid")
    return path


def _git_commit(repo: Path, message: str, date: str) -> str:
    _git(
        repo,
        "commit",
        "-m",
        message,
        env={"GIT_AUTHOR_DATE": date, "GIT_COMMITTER_DATE": date},
    )
    return _git(repo, "rev-parse", "HEAD")


def _run_guards_concurrently(
    commands: tuple[tuple[str, ...], ...],
) -> list[subprocess.CompletedProcess[str]]:
    barrier = Barrier(len(commands) + 1)

    def run_after_barrier(*arguments: str) -> subprocess.CompletedProcess[str]:
        barrier.wait()
        return _run_guard(*arguments)

    with ThreadPoolExecutor(max_workers=len(commands)) as executor:
        futures = [executor.submit(run_after_barrier, *command) for command in commands]
        barrier.wait()
        return [future.result() for future in futures]


def test_same_identifier_is_rejected(isolate_guard_root: Path) -> None:
    first = _run_guard("same-task", "--goal", "same task target")
    second = _run_guard("same-task", "--goal", "same task target")

    assert first.returncode == 0
    assert second.returncode == 3
    assert f"EXISTS={isolate_guard_root / 'same-task'}" in second.stdout
    assert (isolate_guard_root / "same-task" / "owner.json").is_file()


def test_same_identifier_with_different_branch_is_still_rejected(
    isolate_guard_root: Path,
) -> None:
    first = _run_guard(
        "same-branch-code", "--branch", "codex/first-branch", "--goal", "first target"
    )
    second = _run_guard(
        "same-branch-code", "--branch", "codex/other-branch", "--goal", "second target"
    )

    assert first.returncode == 0
    assert second.returncode == 3
    assert f"DUPLICATE_RUN={isolate_guard_root / 'same-branch-code'}" in second.stdout


def test_same_pr_is_rejected_and_new_identifier_is_rolled_back(
    isolate_guard_root: Path,
) -> None:
    first = _run_guard("task-a", "--pr", "600")
    second = _run_guard("task-b", "--pr", "600")

    assert first.returncode == 0
    assert second.returncode == 3
    assert f"EXISTS={isolate_guard_root / 'pr-600'}" in second.stdout
    assert not (isolate_guard_root / "task-b").exists()
    assert (isolate_guard_root / "task-a" / "owner.json").is_file()
    assert (isolate_guard_root / "pr-600" / "owner.json").is_file()


def test_same_branch_is_rejected_and_new_identifier_is_rolled_back(
    isolate_guard_root: Path,
) -> None:
    first = _run_guard("task-a", "--branch", "v2/shared-branch", "--goal", "first target")
    second = _run_guard("task-b", "--branch", "v2/shared-branch", "--goal", "second target")

    branch_guard = isolate_guard_root / "branch-v2__shared-branch"
    assert first.returncode == 0
    assert second.returncode == 3
    assert f"EXISTS={branch_guard}" in second.stdout
    assert not (isolate_guard_root / "task-b").exists()
    assert (isolate_guard_root / "task-a" / "owner.json").is_file()
    assert (branch_guard / "owner.json").is_file()


def test_same_goal_is_rejected(isolate_guard_root: Path) -> None:
    first = _run_guard("task-a", "--goal", "ranking-first-rate")
    second = _run_guard("task-b", "--goal", "ranking-first-rate")

    assert first.returncode == 0
    assert second.returncode == 3
    assert f"EXISTS={isolate_guard_root / 'goal-ranking-first-rate'}" in second.stdout
    assert not (isolate_guard_root / "task-b").exists()


def test_goal_is_normalized_with_nfkc_casefold_and_punctuation(
    isolate_guard_root: Path,
) -> None:
    fullwidth = "\uff26\uff4f\uff4f\uff3fBar"
    first = _run_guard("task-a", "--goal", fullwidth)
    second = _run_guard("task-b", "--goal", "foo bar")

    assert first.returncode == 0
    metadata = json.loads((isolate_guard_root / "task-a" / "owner.json").read_text())
    assert metadata["goal"] == "foo-bar"
    assert metadata["goal_normalized"] == "foo-bar"
    assert metadata["goal_raw"] == fullwidth
    assert second.returncode == 3


@pytest.mark.parametrize("date_format", ["compact", "legacy"])
@pytest.mark.parametrize("dimension", ["identifier", "branch", "goal"])
def test_recent_seven_day_lookback_checks_both_date_formats(
    isolate_guard_root: Path,
    tmp_path: Path,
    date_format: str,
    dimension: str,
) -> None:
    fixed_now = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    old_day = fixed_now.date() - timedelta(days=3)
    date_key = old_day.strftime("%Y%m%d" if date_format == "compact" else "%Y-%m-%d")
    old_root = tmp_path / f"run-guard-{date_key}"

    if dimension == "identifier":
        existing = old_root / "shared-id"
        command = ["shared-id", "--goal", "new target"]
    elif dimension == "branch":
        existing = old_root / "branch-v2__shared-branch"
        command = ["new-id", "--branch", "v2/shared-branch", "--goal", "new target"]
    else:
        existing = old_root / "goal-Mixed Target_Name"
        command = ["new-id", "--goal", "mixed target name"]
    existing.mkdir(parents=True)

    result = _run_guard(*command)

    assert result.returncode == 3
    assert f"EXISTS={existing}" in result.stdout


def test_similar_goal_is_blocked_at_jaccard_threshold_and_can_be_declared_distinct(
    isolate_guard_root: Path,
) -> None:
    original = "MSA r1 alpha_beta gamma 20261213"
    first = _run_guard("task-a", "--goal", original)
    blocked = _run_guard(
        "task-b",
        "--goal",
        "unified read-only alpha beta gamma v2 20261214",
    )
    distinct = _run_guard(
        "task-c",
        "--goal",
        "unified read-only alpha beta gamma v2 20261214",
        "--distinct-from",
        original,
    )

    assert first.returncode == 0
    assert blocked.returncode == 3
    assert f"SIMILAR={isolate_guard_root / 'task-a'}" not in blocked.stdout
    expected = isolate_guard_root / "goal-msa-r1-alpha-beta-gamma-20261213"
    assert f"SIMILAR={expected}" in blocked.stdout
    assert distinct.returncode == 0


def test_goal_is_required_unless_pr_or_continue_is_supplied(
    isolate_guard_root: Path,
) -> None:
    missing = _run_guard("no-goal")
    empty = _run_guard("empty-goal", "--goal", "___")
    pr_task = _run_guard("pr-task", "--pr", "612")

    assert missing.returncode == 2
    assert "goal is required" in missing.stderr
    assert empty.returncode == 2
    assert "normalizes to an empty value" in empty.stderr
    assert pr_task.returncode == 0


def test_continue_of_requires_recent_code_and_claims_only_new_identifier(
    isolate_guard_root: Path,
) -> None:
    original = _run_guard("original-task", "--goal", "ongoing work")
    missing = _run_guard("new-task", "--continue-of", "missing-task")
    continued = _run_guard(
        "new-task",
        "--continue-of",
        "original-task",
        "--goal",
        "new target metadata",
    )

    assert original.returncode == 0
    assert missing.returncode == 2
    assert "CONTINUE_NOT_FOUND=missing-task" in missing.stdout
    assert continued.returncode == 0
    assert (isolate_guard_root / "new-task" / "owner.json").is_file()
    assert not (isolate_guard_root / "goal-new-target-metadata").exists()
    metadata = json.loads((isolate_guard_root / "new-task" / "owner.json").read_text())
    assert metadata["continued_from"] == "original-task"
    assert metadata["goal"] == "new-target-metadata"


@pytest.mark.parametrize("dimension", ["goal", "branch", "pr"])
def test_sibling_continuations_reject_same_normalized_target(
    isolate_guard_root: Path,
    dimension: str,
) -> None:
    source = _run_guard("source-task", "--goal", "source target")
    first_args = ["first-continuation", "--continue-of", "source-task"]
    second_args = ["second-continuation", "--continue-of", "source-task"]
    if dimension == "goal":
        first_args.extend(["--goal", "\uff26\uff4f\uff4f_Bar"])
        second_args.extend(["--goal", "foo bar"])
    elif dimension == "branch":
        first_args.extend(["--branch", "codex/shared-branch", "--goal", "first target"])
        second_args.extend(["--branch", "codex/shared-branch", "--goal", "second target"])
    else:
        first_args.extend(["--pr", "812", "--goal", "first target"])
        second_args.extend(["--pr", "812", "--goal", "second target"])

    first = _run_guard(*first_args)
    preview = _run_guard(*second_args, "--check-only")
    blocked = _run_guard(*second_args)

    assert source.returncode == first.returncode == 0
    assert preview.returncode == blocked.returncode == 3
    assert "EXISTS=" in preview.stdout
    assert "EXISTS=" in blocked.stdout
    assert not (isolate_guard_root / "second-continuation").exists()


def test_parent_itself_does_not_block_first_same_goal_continuation() -> None:
    source = _run_guard("source-task", "--goal", "shared target")
    continuation = _run_guard(
        "first-continuation",
        "--continue-of",
        "source-task",
        "--goal",
        "shared target",
    )

    assert source.returncode == continuation.returncode == 0


@pytest.mark.parametrize("dimension", ["pr", "branch"])
@pytest.mark.parametrize("first_kind", ["general", "continuation"])
def test_general_and_continuation_share_live_pr_and_branch_claims(
    isolate_guard_root: Path,
    dimension: str,
    first_kind: str,
) -> None:
    parent = _run_guard("shared-key-parent", "--goal", "parent target")
    key_args = ["--pr", "1170"] if dimension == "pr" else ["--branch", "codex/shared-key"]
    if first_kind == "general":
        first = _run_guard("first-general", *key_args, "--goal", "existing target")
        second = _run_guard(
            "second-continuation",
            "--continue-of",
            "shared-key-parent",
            *key_args,
            "--goal",
            "different continuation target",
        )
    else:
        first = _run_guard(
            "first-continuation",
            "--continue-of",
            "shared-key-parent",
            *key_args,
            "--goal",
            "first continuation target",
        )
        second = _run_guard("second-general", *key_args, "--goal", "later target")

    assert parent.returncode == first.returncode == 0
    assert second.returncode == 3
    assert "LIVE_KEY_CONFLICT=" in second.stdout
    assert "CONFLICT_CODE=" in second.stdout
    assert "CONFLICT_CONVERSATION=" in second.stdout
    assert "CONFLICT_CREATED_AT=" in second.stdout
    assert "NEXT=" in second.stdout


def test_continuation_can_reuse_pr_and_branch_from_its_ancestor(
    isolate_guard_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    source = _run_guard(
        "ancestor-root",
        "--pr",
        "812",
        "--branch",
        "codex/ancestor-shared",
        "--goal",
        "ancestor target",
    )
    parent = _run_guard(
        "ancestor-child",
        "--continue-of",
        "ancestor-root",
        "--pr",
        "812",
        "--branch",
        "codex/ancestor-shared",
        "--goal",
        "child target",
    )
    now = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    monkeypatch.setenv("MSA_RUN_GUARD_NOW", (now + timedelta(minutes=31)).isoformat())
    grandchild = _run_guard(
        "ancestor-grandchild",
        "--continue-of",
        "ancestor-child",
        "--pr",
        "812",
        "--branch",
        "codex/ancestor-shared",
        "--goal",
        "grandchild target",
    )

    assert source.returncode == parent.returncode == grandchild.returncode == 0


@pytest.mark.parametrize("terminal", ["released", "done"])
def test_terminal_pr_claim_does_not_block_a_new_registration(
    isolate_guard_root: Path,
    terminal: str,
) -> None:
    parent = _run_guard("terminal-pr-parent", "--goal", "parent target")
    original = _run_guard("terminal-pr-owner", "--pr", "917")
    if terminal == "released":
        closed = _run_guard(
            "--release", "terminal-pr-owner", "--reason", "synthetic release fixture"
        )
        assert closed.returncode == 0
    else:
        (isolate_guard_root / "terminal-pr-owner" / "DONE").write_text("{}\n")
    replacement = _run_guard(
        "replacement-pr-owner",
        "--continue-of",
        "terminal-pr-parent",
        "--pr",
        "917",
        "--goal",
        "replacement target",
    )

    assert parent.returncode == original.returncode == 0
    assert replacement.returncode == 0


def test_malformed_owner_fails_closed_for_live_key_scan(
    isolate_guard_root: Path,
) -> None:
    malformed = isolate_guard_root / "uncertain-owner"
    malformed.mkdir(parents=True)
    (malformed / "owner.json").write_text("{not-json", encoding="utf-8")

    blocked = _run_guard("candidate-owner", "--pr", "918")

    assert blocked.returncode == 3
    assert f"EXISTS={malformed / 'owner.json'}" in blocked.stdout
    assert "CONFLICT_CODE=uncertain-owner" in blocked.stdout


def test_local_pr_branch_mapping_blocks_cross_dimension_collision(
    isolate_guard_root: Path,
) -> None:
    pr_owner = _run_guard("pr-only-owner", "--pr", "923")
    mapping = isolate_guard_root / "historical-pr-branch-link"
    mapping.mkdir()
    (mapping / "owner.json").write_text(
        json.dumps(
            {
                "code": "historical-pr-branch-link",
                "pr": 923,
                "branch": "codex/linked-branch",
                "continued_from": None,
            }
        ),
        encoding="utf-8",
    )
    (mapping / "DONE").write_text("{}\n", encoding="utf-8")

    blocked = _run_guard(
        "branch-only-owner",
        "--branch",
        "codex/linked-branch",
        "--goal",
        "linked branch target",
    )

    assert pr_owner.returncode == 0
    assert blocked.returncode == 3
    assert "LIVE_KEY_CONFLICT=BRANCH_PR=codex/linked-branch" in blocked.stdout
    assert "CONFLICT_CODE=pr-only-owner" in blocked.stdout


def test_concurrent_general_and_continuation_same_pr_exactly_one_for_20_rounds(
    isolate_guard_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    for round_index in range(20):
        guard_root = tmp_path / f"concurrent-round-{round_index}"
        monkeypatch.setenv("MSA_RUN_GUARD_ROOT", str(guard_root))
        parent = _run_guard(
            f"concurrent-parent-{round_index}",
            "--goal",
            f"parent target {round_index}",
        )
        assert parent.returncode == 0
        commands: tuple[tuple[str, ...], ...] = tuple(
            [
                (f"general-{round_index}-{index}", "--pr", "991")
                for index in range(10)
            ]
            + [
                (
                    f"continuation-{round_index}-{index}",
                    "--continue-of",
                    f"concurrent-parent-{round_index}",
                    "--pr",
                    "991",
                    "--goal",
                    f"child target {round_index}-{index}",
                )
                for index in range(10)
            ]
        )

        results = _run_guards_concurrently(commands)

        assert sum(result.returncode == 0 for result in results) == 1
        assert sum(result.returncode == 3 for result in results) == 19
        assert all(result.returncode in {0, 3} for result in results)


def test_check_only_for_continuation_is_read_only(tmp_path: Path) -> None:
    guard_root = tmp_path / "run-guard-root"
    environment = {
        "MSA_RUN_GUARD_ROOT": str(guard_root),
        "MSA_RUN_GUARD_NOW": datetime(2026, 12, 18, 12, tzinfo=TAIPEI).isoformat(),
    }
    source = _run_guard("source-task", "--goal", "source target", extra_env=environment)
    preview = _run_guard(
        "preview-continuation",
        "--continue-of",
        "source-task",
        "--goal",
        "candidate target",
        "--check-only",
        extra_env=environment,
    )

    assert source.returncode == preview.returncode == 0
    assert not (tmp_path / ".run-guard-continuation-locks").exists()
    assert not (guard_root / "preview-continuation").exists()


def test_malformed_owner_metadata_fails_closed_for_continuations(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    source = _run_guard("source-task", "--goal", "source target")
    now = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    old_root = tmp_path / f"run-guard-{now.date() - timedelta(days=1):%Y%m%d}"
    malformed = old_root / "uncertain-task"
    malformed.mkdir(parents=True)
    (malformed / "owner.json").write_text("{not-json", encoding="utf-8")
    preview = _run_guard(
        "new-continuation",
        "--continue-of",
        "source-task",
        "--goal",
        "candidate target",
        "--check-only",
    )

    assert source.returncode == 0
    assert preview.returncode == 3
    assert f"EXISTS={malformed / 'owner.json'}" in preview.stdout
    assert not (isolate_guard_root / "new-continuation").exists()


def test_distinct_sibling_targets_remain_parallel_and_released_target_is_free(
    isolate_guard_root: Path,
) -> None:
    source = _run_guard("source-task", "--goal", "source target")
    first = _run_guard(
        "first-continuation",
        "--continue-of",
        "source-task",
        "--branch",
        "codex/first-branch",
        "--goal",
        "first target",
    )
    second = _run_guard(
        "second-continuation",
        "--continue-of",
        "source-task",
        "--branch",
        "codex/second-branch",
        "--goal",
        "second target",
    )
    released = _run_guard(
        "--release",
        "first-continuation",
        "--reason",
        "synthetic release fixture",
    )
    replacement = _run_guard(
        "replacement-continuation",
        "--continue-of",
        "source-task",
        "--branch",
        "codex/first-branch",
        "--goal",
        "first target",
    )

    assert source.returncode == first.returncode == second.returncode == 0
    assert released.returncode == replacement.returncode == 0
    assert not (isolate_guard_root / "goal-first-target").exists()


def test_sibling_continuation_across_legacy_date_root_and_owner_format(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    now = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    old_root = tmp_path / f"run-guard-{now.date() - timedelta(days=2):%Y-%m-%d}"
    old_claim = old_root / "legacy-continuation"
    old_claim.mkdir(parents=True)
    (old_claim / "owner.json").write_text(
        json.dumps(
            {
                "code": "legacy-continuation",
                "continued_from": "source-task",
                "goal": "\uff26\uff4f\uff4f_Bar",
                "branch": None,
                "pr": None,
            }
        ),
        encoding="utf-8",
    )
    source = _run_guard("source-task", "--goal", "source target")
    preview = _run_guard(
        "new-continuation",
        "--continue-of",
        "source-task",
        "--goal",
        "foo bar",
        "--check-only",
    )

    assert source.returncode == 0
    assert preview.returncode == 3
    assert f"EXISTS={old_claim}" in preview.stdout
    assert not (isolate_guard_root / "new-continuation").exists()


def test_concurrent_same_parent_same_goal_allows_exactly_one_claim(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    source = _run_guard("source-task", "--goal", "source target")
    assert source.returncode == 0
    output_root = tmp_path / "distinct-output-roots"
    output_root.mkdir()
    results = _run_guards_concurrently(
        (
            (
                "concurrent-continuation-a",
                "--continue-of",
                "source-task",
                "--branch",
                "codex/continuation-a",
                "--goal",
                "same sibling target",
                "--output-root",
                str(output_root / "a"),
            ),
            (
                "concurrent-continuation-b",
                "--continue-of",
                "source-task",
                "--branch",
                "codex/continuation-b",
                "--goal",
                "same sibling target",
                "--output-root",
                str(output_root / "b"),
            ),
        )
    )

    assert sorted(result.returncode for result in results) == [0, 3]
    loser = next(result for result in results if result.returncode == 3)
    assert "EXISTS=" in loser.stdout
    assert (
        sum(
            (isolate_guard_root / code / "owner.json").is_file()
            for code in ("concurrent-continuation-a", "concurrent-continuation-b")
        )
        == 1
    )


def test_release_frees_goal_and_branch_for_reoccupation(
    isolate_guard_root: Path,
) -> None:
    claimed = _run_guard("blocked-task", "--branch", "shared/branch", "--goal", "same target")
    released = _run_guard(
        "--release",
        "blocked-task",
        "--reason",
        "precondition failed before work",
    )
    marker = json.loads((isolate_guard_root / "blocked-task" / "RELEASED").read_text())
    reclaimed = _run_guard("retry-task", "--branch", "shared/branch", "--goal", "same target")

    assert claimed.returncode == 0
    assert released.returncode == 0
    assert marker["code"] == "blocked-task"
    assert marker["reason"] == "precondition failed before work"
    assert datetime.fromisoformat(marker["released_at"]).tzinfo is not None
    assert reclaimed.returncode == 0
    assert (
        isolate_guard_root / "goal-same-target" / "claims" / "retry-task" / "owner.json"
    ).is_file()


def test_same_identifier_with_changed_goal_prints_original_target(
    isolate_guard_root: Path,
) -> None:
    first = _run_guard("same-code", "--goal", "original_target")
    retry = _run_guard("same-code", "--goal", "different target")

    assert first.returncode == 0
    assert retry.returncode == 3
    assert "ORIGINAL_GOAL=original_target" in retry.stdout


def test_only_one_concurrent_claim_of_same_goal_succeeds() -> None:
    with ThreadPoolExecutor(max_workers=2) as executor:
        futures = [
            executor.submit(_run_guard, "concurrent-a", "--goal", "one shared target"),
            executor.submit(_run_guard, "concurrent-b", "--goal", "one shared target"),
        ]
        results = [future.result() for future in futures]

    assert sorted(result.returncode for result in results) == [0, 3]


def test_g2_reproduces_missing_goal_case_from_pr_679_against_pr_682(
    isolate_guard_root: Path,
) -> None:
    legacy_id = isolate_guard_root / "v2-forward-scoreboard-cli"
    legacy_branch = isolate_guard_root / "branch-v2__forward-scoreboard-cli"
    legacy_id.mkdir(parents=True)
    legacy_branch.mkdir()
    owner = {
        "created_at": datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"]).isoformat(),
        "code": "v2-forward-scoreboard-cli",
        "pr": None,
        "branch": "v2/forward-scoreboard-cli",
        "goal": None,
    }
    (legacy_id / "owner.json").write_text(json.dumps(owner), encoding="utf-8")
    (legacy_branch / "owner.json").write_text(json.dumps(owner), encoding="utf-8")

    result = _run_guard(
        "v2-forward-scoreboard-cli-20261213",
        "--branch",
        "v2/forward-scoreboard-cli-20261213",
        "--goal",
        "unified read-only forward scoreboard CLI",
    )

    assert result.returncode == 3
    assert f"SIMILAR={legacy_id}" in result.stdout


def test_legacy_goalless_scan_skips_generated_owner_indexes(
    isolate_guard_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_guard_module()
    now = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    canonical_codes = (
        "legacy-no-goal",
        "continued-legacy-code",
        "output-root-legacy-code",
    )
    isolate_guard_root.mkdir(parents=True)
    for code in canonical_codes:
        owner_path = isolate_guard_root / code
        owner_path.mkdir()
        owner = {
            "created_at": now.isoformat(),
            "code": code,
            "pr": None,
            "branch": f"v2/{code}",
            "goal": None,
        }
        (owner_path / "owner.json").write_text(json.dumps(owner), encoding="utf-8")

    generated_indexes = (
        f"continued-{'a' * 64}-branch-{'b' * 64}",
        f"output-root-{'c' * 64}",
    )
    source_owner = isolate_guard_root / canonical_codes[0] / "owner.json"
    for name in generated_indexes:
        alias_path = isolate_guard_root / name
        alias_path.mkdir()
        (alias_path / "owner.json").write_bytes(source_owner.read_bytes())

    owner_opens = 0
    original_path_open = Path.open

    def counted_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        nonlocal owner_opens
        if path.name == "owner.json":
            owner_opens += 1
        return cast(Any, original_path_open(path, *args, **kwargs))

    monkeypatch.setattr(Path, "open", counted_open)
    scan = module._GuardScan([isolate_guard_root])
    records = module._legacy_goalless_records([isolate_guard_root], scan)

    assert {path.name for path, _target, _aliases in records} == set(canonical_codes)
    assert owner_opens == len(canonical_codes)


def test_legacy_date_folder_collision_is_rejected(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    date_key = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"]).strftime("%Y-%m-%d")
    legacy_item = tmp_path / f"run-guard-{date_key}" / "legacy-task"
    legacy_item.parent.mkdir()
    legacy_item.mkdir()

    result = _run_guard("legacy-task", "--goal", "legacy target")

    assert result.returncode == 3
    assert f"EXISTS={legacy_item}" in result.stdout
    assert not (isolate_guard_root / "legacy-task").exists()


def test_owner_metadata_records_all_invocation_fields(isolate_guard_root: Path) -> None:
    result = _run_guard(
        "task-a",
        "--pr",
        "600",
        "--branch",
        "v2/guard",
        "--goal",
        "shared-target",
    )

    assert result.returncode == 0
    metadata = json.loads((isolate_guard_root / "task-a" / "owner.json").read_text())
    assert metadata["code"] == "task-a"
    assert metadata["pr"] == 600
    assert metadata["branch"] == "v2/guard"
    assert metadata["goal"] == "shared-target"
    assert isinstance(metadata["pid"], int)
    created_at = datetime.fromisoformat(metadata["created_at"])
    assert created_at.tzinfo is not None
    assert created_at.utcoffset() == datetime.now(TAIPEI).utcoffset()


def test_date_cannot_be_overridden_by_an_argument(isolate_guard_root: Path) -> None:
    result = _run_guard("task-a", "--date", "20000101")

    assert result.returncode == 2
    assert "unrecognized arguments: --date 20000101" in result.stderr
    assert not isolate_guard_root.exists()


def test_preview_cannot_be_abbreviated_into_a_silent_non_claim(isolate_guard_root: Path) -> None:
    assert _run_guard("task-a", "--check").returncode == 2
    assert not isolate_guard_root.exists()


def test_invalid_guard_root_is_not_a_successful_preview(isolate_guard_root: Path) -> None:
    isolate_guard_root.write_text("existing file")
    assert _run_guard("task-a", "--check-only").returncode == 1
    assert _run_guard("task-a").returncode == 1
    assert isolate_guard_root.read_text() == "existing file"


def test_output_root_blocks_two_ordinary_claims_and_rolls_back_loser(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    output_root = tmp_path / "study-output"
    first = _run_guard(
        "writer-a",
        "--goal",
        "first unrelated target",
        "--output-root",
        str(output_root),
    )
    second = _run_guard(
        "writer-b",
        "--goal",
        "second unrelated target",
        "--output-root",
        str(output_root),
    )

    assert first.returncode == 0
    assert second.returncode == 3
    assert (isolate_guard_root / "writer-a" / "owner.json").is_file()
    assert not (isolate_guard_root / "writer-b").exists()
    assert not output_root.exists()
    owner = json.loads((isolate_guard_root / "writer-a" / "owner.json").read_text())
    assert owner["output_root_normalized"] == "study-output"
    assert isinstance(owner["output_root_key"], str)


def test_output_root_blocks_child_when_parent_claim_already_started(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    parent_root = tmp_path / "parent-output"
    child_root = parent_root / "child-output"
    parent = _run_guard(
        "parent-writer",
        "--goal",
        "parent output",
        "--output-root",
        str(parent_root),
    )
    assert parent.returncode == 0
    assert not parent_root.exists()

    # Model the owner starting its output after the guard reservation returns.
    parent_root.mkdir()
    child = _run_guard(
        "child-writer",
        "--goal",
        "nested child output",
        "--output-root",
        str(child_root),
    )

    assert child.returncode == 3
    assert "EXISTS=" in child.stdout
    assert not (isolate_guard_root / "child-writer").exists()
    assert not child_root.exists()


def test_output_root_parent_owner_blocks_existing_parent_and_nested_child(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    parent_root = tmp_path / "parent-output"
    child_root = parent_root / "child-output"
    parent = _run_guard(
        "parent-owner",
        "--goal",
        "parent output owner",
        "--output-root",
        str(parent_root),
    )
    assert parent.returncode == 0
    parent_root.mkdir()

    # The existing parent path and a nested child both overlap the active claim.
    barrier = Barrier(3)

    def run_after_barrier(*arguments: str) -> subprocess.CompletedProcess[str]:
        barrier.wait()
        return _run_guard(*arguments)

    with ThreadPoolExecutor(max_workers=2) as executor:
        parent_future = executor.submit(
            run_after_barrier,
            "parent-contender",
            "--goal",
            "second parent output",
            "--output-root",
            str(parent_root),
        )
        child_future = executor.submit(
            run_after_barrier,
            "child-contender",
            "--goal",
            "nested child output",
            "--output-root",
            str(child_root),
        )
        barrier.wait()
        parent_attempt = parent_future.result()
        child_attempt = child_future.result()

    assert parent_attempt.returncode == 3
    assert "DUPLICATE_RUN=" in parent_attempt.stdout
    assert child_attempt.returncode == 3
    assert not (isolate_guard_root / "parent-contender").exists()
    assert not (isolate_guard_root / "child-contender").exists()
    assert not child_root.exists()


def test_output_root_child_first_makes_parent_request_invalid(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    parent_root = tmp_path / "parent-output"
    parent_root.mkdir()
    child_root = parent_root / "child-output"

    child = _run_guard(
        "child-owner",
        "--goal",
        "nested child output",
        "--output-root",
        str(child_root),
    )
    parent = _run_guard(
        "parent-contender",
        "--goal",
        "parent output",
        "--output-root",
        str(parent_root),
    )

    # Once A exists, a new parent claim is rejected by the existing-path
    # contract. It must not be mistaken for a successful overlap check.
    assert child.returncode == 0
    assert parent.returncode == 2
    assert (isolate_guard_root / "child-owner" / "owner.json").is_file()
    assert not (isolate_guard_root / "parent-contender").exists()


def test_output_root_allows_non_overlapping_sibling_subdirectories(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    parent = tmp_path / "existing-parent"
    parent.mkdir()
    first = _run_guard(
        "sibling-a",
        "--goal",
        "first sibling output",
        "--output-root",
        str(parent / "a"),
    )
    second = _run_guard(
        "sibling-b",
        "--goal",
        "second sibling output",
        "--output-root",
        str(parent / "b"),
    )

    assert first.returncode == second.returncode == 0
    assert (isolate_guard_root / "sibling-a" / "owner.json").is_file()
    assert (isolate_guard_root / "sibling-b" / "owner.json").is_file()
    assert not (parent / "a").exists()
    assert not (parent / "b").exists()


def test_output_root_blocks_normal_against_continue_of_claim(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    output_root = tmp_path / "shared-output"
    original = _run_guard("original", "--goal", "source task")
    normal = _run_guard(
        "normal-writer",
        "--goal",
        "normal goal",
        "--output-root",
        str(output_root),
    )
    continued = _run_guard(
        "continued-writer",
        "--continue-of",
        "original",
        "--goal",
        "continued goal",
        "--output-root",
        str(output_root),
    )

    assert original.returncode == normal.returncode == 0
    assert continued.returncode == 3
    assert not (isolate_guard_root / "continued-writer").exists()
    assert not output_root.exists()


def test_output_root_synchronously_blocks_ordinary_against_continue(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    source = _run_guard("continue-source", "--goal", "source task")
    output_root = tmp_path / "ordinary-continue-race"
    assert source.returncode == 0

    results = _run_guards_concurrently(
        (
            (
                "ordinary-race",
                "--branch",
                "codex/ordinary-race",
                "--goal",
                "ordinary unrelated target",
                "--output-root",
                str(output_root),
            ),
            (
                "continued-race",
                "--continue-of",
                "continue-source",
                "--branch",
                "codex/continued-race",
                "--goal",
                "continuation unrelated target",
                "--output-root",
                str(output_root),
            ),
        )
    )

    assert sorted(result.returncode for result in results) == [0, 3]
    loser = next(result for result in results if result.returncode == 3)
    assert "output-root-" in loser.stdout
    assert (
        sum(
            (isolate_guard_root / code / "owner.json").is_file()
            for code in ("ordinary-race", "continued-race")
        )
        == 1
    )
    if results[0].returncode == 3:
        assert not (isolate_guard_root / "ordinary-race").exists()
        assert not (isolate_guard_root / "branch-codex__ordinary-race").exists()
        assert not (isolate_guard_root / "goal-ordinary-unrelated-target").exists()
    else:
        assert not (isolate_guard_root / "continued-race").exists()
    assert not output_root.exists()


def test_output_root_synchronously_blocks_distinct_continuations(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    source_a = _run_guard("source-a", "--goal", "first source task")
    source_b = _run_guard("source-b", "--goal", "second source task")
    output_root = tmp_path / "continue-continue-race"
    assert source_a.returncode == source_b.returncode == 0

    results = _run_guards_concurrently(
        (
            (
                "continued-race-a",
                "--continue-of",
                "source-a",
                "--branch",
                "codex/continued-race-a",
                "--goal",
                "first continuation target",
                "--output-root",
                str(output_root),
            ),
            (
                "continued-race-b",
                "--continue-of",
                "source-b",
                "--branch",
                "codex/continued-race-b",
                "--goal",
                "second continuation target",
                "--output-root",
                str(output_root),
            ),
        )
    )

    assert sorted(result.returncode for result in results) == [0, 3]
    loser = next(result for result in results if result.returncode == 3)
    assert "output-root-" in loser.stdout
    assert (
        sum(
            (isolate_guard_root / code / "owner.json").is_file()
            for code in ("continued-race-a", "continued-race-b")
        )
        == 1
    )
    loser_code = "continued-race-a" if results[0].returncode == 3 else "continued-race-b"
    assert not (isolate_guard_root / loser_code).exists()
    assert not output_root.exists()


def test_output_root_blocks_two_continue_of_claims_but_distinct_roots_work(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    original = _run_guard("original", "--goal", "source task")
    shared = tmp_path / "shared-output"
    first = _run_guard(
        "continued-a",
        "--continue-of",
        "original",
        "--goal",
        "first continuation",
        "--output-root",
        str(shared),
    )
    blocked = _run_guard(
        "continued-b",
        "--continue-of",
        "original",
        "--goal",
        "second continuation",
        "--output-root",
        str(shared),
    )
    different = _run_guard(
        "continued-c",
        "--continue-of",
        "original",
        "--goal",
        "third continuation",
        "--output-root",
        str(tmp_path / "different-output"),
    )

    assert original.returncode == first.returncode == different.returncode == 0
    assert blocked.returncode == 3
    assert not (isolate_guard_root / "continued-b").exists()
    assert not shared.exists()
    assert not (tmp_path / "different-output").exists()


def test_output_root_is_not_claimed_by_check_only(isolate_guard_root: Path, tmp_path: Path) -> None:
    fresh_root = tmp_path / "fresh-preview-output"
    fresh_preview = _run_guard(
        "fresh-preview",
        "--goal",
        "fresh preview",
        "--output-root",
        str(fresh_root),
        "--check-only",
    )
    output_root = tmp_path / "preview-output"
    claimed = _run_guard(
        "writer",
        "--goal",
        "preview target",
        "--output-root",
        str(output_root),
    )
    preview = _run_guard(
        "preview",
        "--goal",
        "another target",
        "--output-root",
        str(output_root),
        "--check-only",
    )

    assert fresh_preview.returncode == 0
    assert not (isolate_guard_root / "fresh-preview").exists()
    assert not fresh_root.exists()
    assert claimed.returncode == 0
    assert preview.returncode == 3
    assert not (isolate_guard_root / "preview").exists()
    assert not output_root.exists()


@pytest.mark.parametrize("iteration", range(200))
def test_output_root_claim_has_atomic_concurrent_winner(
    iteration: int,
    isolate_guard_root: Path, tmp_path: Path
) -> None:
    del iteration
    output_root = tmp_path / "race-output"
    results = _run_guards_concurrently(
        (
            (
                "race-a",
                "--branch",
                "codex/race-a",
                "--goal",
                "first unrelated target",
                "--output-root",
                str(output_root),
            ),
            (
                "race-b",
                "--branch",
                "codex/race-b",
                "--goal",
                "second unrelated target",
                "--output-root",
                str(output_root),
            ),
        )
    )

    assert sorted(result.returncode for result in results) == [0, 3]
    loser = next(result for result in results if result.returncode == 3)
    assert "LIVE_KEY_CONFLICT=UNKNOWN" not in loser.stdout
    assert "output-root-" in loser.stdout
    assert (
        sum((isolate_guard_root / code / "owner.json").is_file() for code in ("race-a", "race-b"))
        == 1
    )
    if results[0].returncode == 3:
        assert not (isolate_guard_root / "race-a").exists()
        assert not (isolate_guard_root / "branch-codex__race-a").exists()
        assert not (isolate_guard_root / "goal-first-unrelated-target").exists()
    else:
        assert not (isolate_guard_root / "race-b").exists()
        assert not (isolate_guard_root / "branch-codex__race-b").exists()
        assert not (isolate_guard_root / "goal-second-unrelated-target").exists()
    assert not output_root.exists()


@pytest.mark.parametrize("published", [True, False])
def test_guard_refresh_rechecks_an_incomplete_owner_under_lock(
    isolate_guard_root: Path, published: bool
) -> None:
    directory = isolate_guard_root / "concurrent"
    directory.mkdir(parents=True)
    owner = directory / "owner.json"
    owner.write_text('{"code":', encoding="utf-8")
    scan = run_guard_module._GuardScan([isolate_guard_root])  # pyright: ignore[reportPrivateUsage]
    assert scan.owner_paths() == ([], owner)
    if published:
        owner.write_text('{"code":"concurrent"}', encoding="utf-8")
        assert scan.refresh_owner_paths() == ([directory], None)
    else:
        assert scan.refresh_owner_paths() == ([], owner)
        assert scan.owner_error(directory) is not None


def test_guard_scan_waits_for_publication_before_caching_ctime(
    isolate_guard_root: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = isolate_guard_root / "publishing"
    directory.mkdir(parents=True)
    temporary = directory / ".owner.json-test.tmp"
    temporary.write_text('{"code":"publishing"}', encoding="utf-8")
    (directory / "owner.json").hardlink_to(temporary)

    def finish_publication(_seconds: float) -> None:
        temporary.unlink()

    monkeypatch.setattr(run_guard_module.time, "sleep", finish_publication)
    scan = run_guard_module._GuardScan([isolate_guard_root])  # pyright: ignore[reportPrivateUsage]
    assert scan.owner_paths() == ([directory], None)
    assert not temporary.exists()
    assert scan.refresh_owner_paths() == ([directory], None)


def test_guard_scan_retries_transient_incomplete_owner_json(
    isolate_guard_root: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    owner_dir = isolate_guard_root / "transient-owner"
    owner_dir.mkdir(parents=True)
    owner_path = owner_dir / "owner.json"
    owner_path.write_text('{"code":', encoding="utf-8")
    valid_owner = {"code": "transient-owner", "branch": "codex/transient-owner"}
    original_read_text = Path.read_text
    read_count = 0

    def finish_owner_write(path: Path, *args: Any, **kwargs: Any) -> str:
        nonlocal read_count
        if path == owner_path:
            read_count += 1
            contents = original_read_text(path, *args, **kwargs)
            if read_count == 1:
                owner_path.write_text(json.dumps(valid_owner), encoding="utf-8")
            return contents
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", finish_owner_write)
    scan = run_guard_module._GuardScan([isolate_guard_root])  # pyright: ignore[reportPrivateUsage]

    assert scan._read_owner(owner_dir) == valid_owner  # pyright: ignore[reportPrivateUsage]
    assert read_count == 2


def test_guard_scan_keeps_rejecting_owner_json_that_stays_incomplete(
    isolate_guard_root: Path,
) -> None:
    owner_dir = isolate_guard_root / "persistently-incomplete-owner"
    owner_dir.mkdir(parents=True)
    (owner_dir / "owner.json").write_text('{"code":', encoding="utf-8")
    scan = run_guard_module._GuardScan([isolate_guard_root])  # pyright: ignore[reportPrivateUsage]

    assert scan.owner(owner_dir) == {}
    assert scan.owner_error(owner_dir) is not None


@pytest.mark.parametrize(
    "path_kind",
    ["relative", "parent", "scratch", "outside", "existing_file", "existing_dir", "symlink"],
)
def test_output_root_rejects_unsafe_or_existing_paths(
    isolate_guard_root: Path,
    tmp_path: Path,
    path_kind: str,
) -> None:
    if path_kind == "relative":
        output_root = Path("relative-output")
    elif path_kind == "parent":
        output_root = tmp_path / ".." / "escape"
    elif path_kind == "scratch":
        output_root = tmp_path
    elif path_kind == "outside":
        output_root = tmp_path.parent / "outside-output"
    elif path_kind == "existing_file":
        output_root = tmp_path / "existing-file"
        output_root.write_text("keep", encoding="utf-8")
    elif path_kind == "existing_dir":
        output_root = tmp_path / "existing-directory"
        output_root.mkdir()
    else:
        target = tmp_path / "symlink-target"
        target.mkdir()
        output_root = tmp_path / "symlink-parent" / "new-output"
        output_root.parent.symlink_to(target, target_is_directory=True)

    result = _run_guard(
        "unsafe",
        "--goal",
        "unsafe target",
        "--output-root",
        str(output_root),
    )
    assert result.returncode == 2
    assert "--output-root" in result.stderr
    assert not (isolate_guard_root / "unsafe").exists()


def test_output_root_claim_normalizes_case_and_unicode_equivalence(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    output_parent = tmp_path / "Output"
    output_parent.mkdir()
    case_alias_parent = tmp_path / "output"
    case_alias_preexists = case_alias_parent.exists()
    if not case_alias_preexists:
        case_alias_parent.mkdir()

    # macOS's default filesystem resolves these parents to the same directory;
    # Linux keeps two directories, so create both before testing the guard's
    # platform-independent case-folded claim key.
    assert output_parent.samefile(case_alias_parent) is case_alias_preexists

    first_root = output_parent / "Café"
    case_equivalent_root = case_alias_parent / "Café"
    unicode_equivalent_root = output_parent / "Cafe\u0301"
    first = _run_guard(
        "writer-a",
        "--goal",
        "first target",
        "--output-root",
        str(first_root),
    )
    second = _run_guard(
        "writer-b",
        "--goal",
        "second target",
        "--output-root",
        str(case_equivalent_root),
    )
    third = _run_guard(
        "writer-c",
        "--goal",
        "third target",
        "--output-root",
        str(unicode_equivalent_root),
    )

    assert first.returncode == 0
    assert second.returncode == 3
    assert third.returncode == 3
    assert not first_root.exists()
    assert not case_equivalent_root.exists()
    assert not unicode_equivalent_root.exists()
    metadata = json.loads((isolate_guard_root / "writer-a" / "owner.json").read_text())
    assert metadata["output_root_normalized"] == "output/café"


def test_output_root_claim_survives_day_boundary(isolate_guard_root: Path, tmp_path: Path) -> None:
    old_now = "2026-12-16T23:59:00+08:00"
    new_now = "2026-12-17T00:01:00+08:00"
    old_root = tmp_path / "run-guard-20261216"
    new_root = tmp_path / "run-guard-20261217"
    output_root = tmp_path / "cross-day-output"
    first = _run_guard(
        "day-one",
        "--goal",
        "first day",
        "--output-root",
        str(output_root),
        extra_env={"MSA_RUN_GUARD_ROOT": str(old_root), "MSA_RUN_GUARD_NOW": old_now},
    )
    second = _run_guard(
        "day-two",
        "--goal",
        "second day",
        "--output-root",
        str(output_root),
        extra_env={"MSA_RUN_GUARD_ROOT": str(new_root), "MSA_RUN_GUARD_NOW": new_now},
    )

    assert first.returncode == 0
    assert second.returncode == 3
    metadata = json.loads((old_root / "day-one" / "owner.json").read_text())
    claim_path = old_root / f"output-root-{metadata['output_root_key']}"
    assert f"EXISTS={claim_path}" in second.stdout
    assert not (new_root / "day-two").exists()


def test_releasing_output_claim_allows_a_new_writer(
    isolate_guard_root: Path, tmp_path: Path
) -> None:
    output_root = tmp_path / "released-output"
    first = _run_guard(
        "first-writer",
        "--goal",
        "first target",
        "--output-root",
        str(output_root),
    )
    released = _run_guard("--release", "first-writer")
    second = _run_guard(
        "second-writer",
        "--goal",
        "second target",
        "--output-root",
        str(output_root),
    )

    assert first.returncode == released.returncode == second.returncode == 0
    assert (isolate_guard_root / "first-writer" / "RELEASED").is_file()
    assert (isolate_guard_root / "second-writer" / "owner.json").is_file()


def test_attempt_log_records_each_decision_reason_and_append_failure_is_nonfatal(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    first = _run_guard("reason-claimed", "--goal", "claimed target")
    preview = _run_guard("reason-preview", "--goal", "preview target", "--check-only")
    active = _run_guard("reason-claimed", "--goal", "claimed target")
    released_task = _run_guard("reason-released", "--goal", "released target")
    released = _run_guard("--release", "reason-released")
    released_duplicate = _run_guard("reason-released", "--goal", "different target")
    branch_owner = _run_guard("reason-branch-a", "--branch", "shared-branch", "--goal", "branch a")
    branch_block = _run_guard("reason-branch-b", "--branch", "shared-branch", "--goal", "branch b")
    pr_owner = _run_guard("reason-pr-a", "--pr", "913")
    pr_block = _run_guard("reason-pr-b", "--pr", "913")
    goal_owner = _run_guard("reason-goal-a", "--goal", "exact target wording")
    goal_block = _run_guard("reason-goal-b", "--goal", "exact target wording")
    similar_owner = _run_guard("reason-similar-a", "--goal", "build shared docs metrics guard")
    similar_block = _run_guard("reason-similar-b", "--goal", "build shared docs metrics report")
    output_root = tmp_path / "reason-output"
    output_owner = _run_guard(
        "reason-output-a", "--goal", "output a", "--output-root", str(output_root)
    )
    output_block = _run_guard(
        "reason-output-b", "--goal", "output b", "--output-root", str(output_root)
    )
    parent = _run_guard("reason-parent", "--goal", "parent goal")
    continued = _run_guard(
        "reason-continuation-a",
        "--continue-of",
        "reason-parent",
        "--goal",
        "continued goal",
    )
    sibling_block = _run_guard(
        "reason-continuation-b",
        "--continue-of",
        "reason-parent",
        "--goal",
        "continued goal",
    )
    missing_parent = _run_guard(
        "reason-missing-child", "--continue-of", "missing-parent", "--goal", "missing goal"
    )
    active_output = tmp_path / "reason-active-output"
    active_parent = _run_guard(
        "reason-active-parent",
        "--goal",
        "recent session alpha beta",
        "--output-root",
        str(active_output),
    )
    active_output.mkdir()
    active_file = active_output / "recent.txt"
    active_file.write_text("recent", encoding="utf-8")
    recent_time = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"]).timestamp() - 120
    os.utime(active_file, (recent_time, recent_time))
    active_parent_block = _run_guard(
        "reason-active-child",
        "--continue-of",
        "reason-active-parent",
        "--goal",
        "fresh child topic gamma",
        extra_env={"TEST_PRESERVE_PARENT_ACTIVITY": "1"},
    )
    bad_args = _run_guard("reason-arg-error")
    invalid_root = tmp_path / "not-a-guard-directory"
    invalid_root.write_text("invalid", encoding="utf-8")
    io_error = _run_guard(
        "reason-io-error",
        "--goal",
        "io error target",
        extra_env={"MSA_RUN_GUARD_ROOT": str(invalid_root)},
    )
    done_task = _run_guard("reason-finished", "--goal", "finished target")
    finished = _run_guard("--finish", "reason-finished", "--result", "914")
    already_done = _run_guard("--finish", "reason-finished", "--result", "914")

    successful = (
        first,
        preview,
        released_task,
        released,
        branch_owner,
        pr_owner,
        goal_owner,
        similar_owner,
        output_owner,
        parent,
        active_parent,
        continued,
        done_task,
        finished,
        already_done,
    )
    failures = [
        (result.args[-5:], result.returncode, result.stdout, result.stderr)
        for result in successful
        if result.returncode != 0
    ]
    assert not failures, failures
    assert all(
        result.returncode == expected
        for result, expected in (
            (active, 3),
            (released_duplicate, 3),
            (branch_block, 3),
            (pr_block, 3),
            (goal_block, 3),
            (similar_block, 3),
            (output_block, 3),
            (sibling_block, 3),
            (missing_parent, 2),
            (active_parent_block, 3),
            (bad_args, 2),
            (io_error, 1),
        )
    )

    attempt_directory = isolate_guard_root.parent / "msa-guard-attempts"
    records = [
        json.loads(line)
        for log in sorted(attempt_directory.glob("*.jsonl"))
        for line in log.read_text(encoding="utf-8").splitlines()
    ]
    reasons = {record["reason"] for record in records}
    assert {
        "CLAIMED",
        "PREVIEW_OK",
        "IDENTIFIER_ACTIVE",
        "IDENTIFIER_RELEASED",
        "BRANCH",
        "PR",
        "GOAL_EXACT",
        "SIMILAR",
        "OUTPUT_ROOT",
        "CONTINUATION_CONFLICT",
        "CONTINUE_NOT_FOUND",
        "PARENT_ACTIVE",
        "ARG_ERROR",
        "IO_ERROR",
        "RELEASED",
        "FINISHED",
        "ALREADY_DONE",
    } <= reasons
    assert all(
        {
            "ts",
            "pid",
            "code",
            "goal_normalized",
            "branch",
            "pr",
            "continue_of",
            "output_root_normalized",
            "check_only",
            "mode",
            "exit",
            "reason",
            "matched_path",
        }
        <= record.keys()
        for record in records
    )

    broken_root = tmp_path / "attempt-failure" / "run-guard-root"
    broken_log_dir = broken_root.parent / "msa-guard-attempts"
    broken_log_dir.parent.mkdir()
    broken_log_dir.write_text("not a directory", encoding="utf-8")
    failure = _run_guard(
        "attempt-log-failure",
        "--goal",
        "still claimed",
        extra_env={"MSA_RUN_GUARD_ROOT": str(broken_root)},
    )
    assert failure.returncode == 0
    assert "WARN=attempt log write failed" in failure.stderr
    assert (broken_root / "attempt-log-failure" / "owner.json").is_file()


def test_attempt_log_reasons_are_read_across_midnight_from_2340(
    isolate_guard_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    start = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"]).replace(
        hour=23, minute=40, second=0, microsecond=0
    )
    monkeypatch.setenv("MSA_RUN_GUARD_NOW", start.isoformat())

    parent = _run_guard("midnight-parent", "--goal", "midnight parent")
    continued = _run_guard(
        "midnight-child-a",
        "--continue-of",
        "midnight-parent",
        "--goal",
        "first continuation",
    )
    sibling = _run_guard(
        "midnight-child-b",
        "--continue-of",
        "midnight-parent",
        "--goal",
        "first continuation",
    )
    missing = _run_guard(
        "midnight-missing-child",
        "--continue-of",
        "missing-parent",
        "--goal",
        "missing continuation",
    )

    assert parent.returncode == continued.returncode == 0
    assert sibling.returncode == 3
    assert missing.returncode == 2
    records = _attempt_records(tmp_path)
    reasons = {record["reason"] for record in records}
    assert {"CLAIMED", "CONTINUATION_CONFLICT", "CONTINUE_NOT_FOUND"} <= reasons
    record_dates = {
        datetime.fromisoformat(timestamp).date()
        for record in records
        if isinstance(timestamp := record.get("ts"), str)
    }
    assert record_dates == {start.date(), (start + timedelta(minutes=31)).date()}


def test_attempt_directory_is_outside_run_guard_namespaces(
    tmp_path: Path,
) -> None:
    project = tmp_path / "scanner-project"
    scratch = project / ".task-data" / "_scratch"
    now = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    root = scratch / f"run-guard-{now:%Y%m%d}"
    root.mkdir(parents=True)
    claimed = _run_guard(
        "scanner-safe",
        "--goal",
        "scanner safe",
        extra_env={"MSA_RUN_GUARD_ROOT": str(root)},
    )
    assert claimed.returncode == 0
    attempts = scratch / "msa-guard-attempts"
    assert attempts.is_dir()
    assert not attempts.name.startswith("run-guard-")
    assert not any(parent.name.startswith("run-guard-") for parent in attempts.parents)

    duplicate_spec = importlib.util.spec_from_file_location(
        "msa_duplicate_lookup_under_test", ROOT / "tools" / "msa_duplicate_lookup.py"
    )
    assert duplicate_spec is not None and duplicate_spec.loader is not None
    duplicate_module = importlib.util.module_from_spec(duplicate_spec)
    sys.modules[duplicate_spec.name] = duplicate_module
    duplicate_spec.loader.exec_module(duplicate_module)
    scan = duplicate_module._scan_continuations(project, now)
    assert [node.code for node in scan.nodes] == ["scanner-safe"]
    assert scan.errors == ()


def test_finish_normal_duplicate_unknown_released_and_result_validation(
    isolate_guard_root: Path,
) -> None:
    claimed = _run_guard("finish-normal", "--goal", "finish target")
    finished = _run_guard(
        "--finish",
        "finish-normal",
        "--result",
        "915",
        "--reason",
        "PR is ready",
        "--next",
        "Review the final handoff",
        "--next-by",
        "owner",
    )
    marker = json.loads((isolate_guard_root / "finish-normal" / "DONE").read_text())
    duplicate = _run_guard(
        "--finish",
        "finish-normal",
        "--result",
        "916",
        "--next",
        "Replace the original next step",
    )
    unknown = _run_guard("--finish", "unknown-finish", "--result", "915")
    released_claim = _run_guard("finish-released", "--goal", "released finish target")
    released = _run_guard("--release", "finish-released")
    rejected_released = _run_guard("--finish", "finish-released", "--result", "915")
    bad_result = _run_guard("--finish", "finish-normal", "--result", "not-a-valid-result")

    assert (
        claimed.returncode
        == finished.returncode
        == released_claim.returncode
        == released.returncode
        == 0
    )
    assert marker["code"] == "finish-normal"
    assert marker["result"] == "915"
    assert marker["reason"] == "PR is ready"
    assert marker["next_step"] == "Review the final handoff"
    assert marker["next_by"] == "owner"
    assert duplicate.returncode == 0 and "ALREADY_DONE=" in duplicate.stdout
    assert unknown.returncode == 2 and "NOT_FOUND=unknown-finish" in unknown.stdout
    assert rejected_released.returncode == 2 and "RELEASED=" in rejected_released.stdout
    assert bad_result.returncode == 0 and "ALREADY_DONE=" in bad_result.stdout


@pytest.mark.parametrize("outcome", ["COMPLETED", "PARTIAL", "BLOCKED", "FAILED"])
@pytest.mark.parametrize("next_by", ["owner", "agent"])
def test_finish_records_next_step_and_assignee(
    isolate_guard_root: Path,
    outcome: str,
    next_by: str,
) -> None:
    claimed = _run_guard(f"next-{outcome.lower()}-{next_by}", "--goal", "next step target")
    finished = _run_guard(
        "--finish",
        f"next-{outcome.lower()}-{next_by}",
        "--result",
        "950",
        "--outcome",
        outcome,
        "--next",
        "Check the saved completion record",
        "--next-by",
        next_by,
    )
    marker = json.loads(
        (isolate_guard_root / f"next-{outcome.lower()}-{next_by}" / "DONE").read_text()
    )

    assert claimed.returncode == finished.returncode == 0
    assert marker["outcome"] == outcome
    assert marker["next_step"] == "Check the saved completion record"
    assert marker["next_by"] == next_by
    assert "WARN=NEXT_STEP_MISSING" not in finished.stdout


@pytest.mark.parametrize("outcome", ["COMPLETED", "PARTIAL", "BLOCKED", "FAILED"])
def test_finish_without_next_step_records_null_and_warns_only_when_unfinished(
    isolate_guard_root: Path,
    outcome: str,
) -> None:
    code = f"missing-next-{outcome.lower()}"
    claimed = _run_guard(code, "--goal", "missing next target")
    finished = _run_guard("--finish", code, "--result", "951", "--outcome", outcome)
    marker = json.loads((isolate_guard_root / code / "DONE").read_text())

    assert claimed.returncode == finished.returncode == 0
    assert marker["next_step"] is None
    assert marker["next_by"] == "agent"
    if outcome == "COMPLETED":
        assert "WARN=NEXT_STEP_MISSING" not in finished.stdout
    else:
        assert "WARN=NEXT_STEP_MISSING" in finished.stdout
        assert "ACTION=NEXT_STEP_MISSING: DONE 已寫入" in finished.stdout
        assert "重跑 --finish 只會回傳 ALREADY_DONE" in finished.stdout
        assert "請保留既有 DONE" in finished.stdout
        assert "未來未完成結案請在首次 --finish 加上 --next 與 --next-by" in finished.stdout


@pytest.mark.parametrize(
    ("next_step", "message"),
    [
        ("x" * 201, "at most 200 characters"),
        ("first line\nsecond line", "single line"),
    ],
)
def test_finish_rejects_invalid_next_step_without_done_marker(
    isolate_guard_root: Path,
    next_step: str,
    message: str,
) -> None:
    claimed = _run_guard("invalid-next", "--goal", "invalid next target")
    rejected = _run_guard(
        "--finish", "invalid-next", "--result", "952", "--next", next_step
    )

    assert claimed.returncode == 0
    assert rejected.returncode == 2
    assert message in rejected.stderr
    assert not (isolate_guard_root / "invalid-next" / "DONE").exists()


@pytest.mark.parametrize(
    "arguments",
    [
        ("--next", "Inspect the saved report"),
        ("--next=Inspect the saved report",),
    ],
)
def test_next_without_finish_errors_without_creating_files(
    tmp_path: Path,
    arguments: tuple[str, ...],
) -> None:
    result = _run_guard(*arguments)

    assert result.returncode == 2
    assert "--next can only be used with --finish" in result.stderr
    assert list(tmp_path.iterdir()) == []


def test_done_claim_is_skipped_for_similarity_but_exact_goal_reports_done(
    isolate_guard_root: Path,
) -> None:
    original = _run_guard("done-similarity-source", "--goal", "build shared docs metrics guard")
    done = _run_guard("--finish", "done-similarity-source", "--result", "917")
    similar = _run_guard("done-similarity-new", "--goal", "build shared docs metrics report")
    exact = _run_guard("done-similarity-exact", "--goal", "build shared docs metrics guard")

    assert original.returncode == done.returncode == similar.returncode == 0
    assert exact.returncode == 3
    assert "DONE=" in exact.stdout


def test_merge_commit_infers_done_and_zero_commit_branch_does_not(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_guard_module()
    merged_repo = _git_repo(tmp_path / "merged-repo")
    (merged_repo / "base.txt").write_text("base", encoding="utf-8")
    _git(merged_repo, "add", "base.txt")
    _git_commit(merged_repo, "base", "2026-12-01T00:00:00+00:00")
    _git(merged_repo, "switch", "-c", "codex/merged-task")
    (merged_repo / "topic.txt").write_text("topic", encoding="utf-8")
    _git(merged_repo, "add", "topic.txt")
    topic_tip = _git_commit(merged_repo, "topic", "2026-12-03T00:00:00+00:00")
    _git(merged_repo, "switch", "main")
    _git(
        merged_repo,
        "merge",
        "--no-ff",
        "codex/merged-task",
        "-m",
        "merge topic",
        env={
            "GIT_AUTHOR_DATE": "2026-12-04T00:00:00+00:00",
            "GIT_COMMITTER_DATE": "2026-12-04T00:00:00+00:00",
        },
    )
    merge_tip = _git(merged_repo, "rev-parse", "HEAD")
    _git(merged_repo, "update-ref", "refs/remotes/origin/main", merge_tip)
    _git(merged_repo, "update-ref", "refs/remotes/origin/codex/merged-task", topic_tip)
    monkeypatch.setattr(module, "REPOSITORY_ROOT", merged_repo)
    owner_path = tmp_path / "merged-owner"
    owner_path.mkdir()
    owner = {
        "code": "merged-task",
        "branch": "codex/merged-task",
        "created_at": "2026-12-02T00:00:00+00:00",
    }
    assert module._inferred_done(owner_path, owner)

    empty_repo = _git_repo(tmp_path / "empty-repo")
    (empty_repo / "base.txt").write_text("base", encoding="utf-8")
    _git(empty_repo, "add", "base.txt")
    base_tip = _git_commit(empty_repo, "base", "2026-12-01T00:00:00+00:00")
    _git(empty_repo, "branch", "codex/empty-task")
    _git(
        empty_repo,
        "merge",
        "--no-ff",
        "codex/empty-task",
        "-m",
        "merge empty branch",
        env={
            "GIT_AUTHOR_DATE": "2026-12-04T00:00:00+00:00",
            "GIT_COMMITTER_DATE": "2026-12-04T00:00:00+00:00",
        },
    )
    empty_merge = _git(empty_repo, "rev-parse", "HEAD")
    _git(empty_repo, "update-ref", "refs/remotes/origin/main", empty_merge)
    _git(empty_repo, "update-ref", "refs/remotes/origin/codex/empty-task", base_tip)
    monkeypatch.setattr(module, "REPOSITORY_ROOT", empty_repo)
    assert not module._inferred_done(
        owner_path,
        {
            "code": "empty-task",
            "branch": "codex/empty-task",
            "created_at": "2026-12-02T00:00:00+00:00",
        },
    )


def test_merged_branch_key_does_not_block_continuation(tmp_path: Path) -> None:
    code = "merged-reusable-branch"
    repo, claimed, not_finished = _merged_registered_task(
        tmp_path, code=code, finish_task=False
    )
    assert claimed.returncode == 0
    assert not_finished is None

    parent = _run_guard_from_stdin(
        repo, "continuation-source", "--goal", "continuation source target"
    )
    parent_path = next(
        Path(line.removeprefix("CREATED="))
        for line in parent.stdout.splitlines()
        if line.startswith("CREATED=") and line.endswith("/continuation-source")
    )
    owner_file = parent_path / "owner.json"
    owner = json.loads(owner_file.read_text(encoding="utf-8"))
    now = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    old_epoch = now.timestamp() - timedelta(minutes=32).total_seconds()
    owner["created_at"] = datetime.fromtimestamp(old_epoch, tz=now.tzinfo).isoformat()
    owner_file.write_text(json.dumps(owner), encoding="utf-8")
    _set_mtime(owner_file, old_epoch)
    _set_mtime(parent_path, old_epoch)
    continuation = _run_guard_from_stdin(
        repo,
        "continued-after-merge",
        "--continue-of",
        "continuation-source",
        "--branch",
        f"codex/{code}",
        "--goal",
        "continued target after merged branch",
    )

    assert parent.returncode == continuation.returncode == 0, continuation.stderr
    assert "WARN=PARENT_DONE" not in continuation.stdout


@pytest.mark.parametrize("mode", ["check-only", "claim"])
def test_recent_output_activity_blocks_continue_of(
    isolate_guard_root: Path,
    tmp_path: Path,
    mode: str,
) -> None:
    output_root = tmp_path / "parent-output"
    parent = _run_guard(
        "active-parent",
        "--goal",
        "parent task target",
        "--output-root",
        str(output_root),
    )
    output_root.mkdir()
    changed = output_root / "active.txt"
    changed.write_text("active", encoding="utf-8")
    now = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    recent = now.timestamp() - 5 * 60
    os.utime(changed, (recent, recent))
    arguments = ["active-child", "--continue-of", "active-parent", "--goal", "child target"]
    if mode == "check-only":
        arguments.append("--check-only")
    continuation = _run_guard(
        *arguments,
        extra_env={"TEST_PRESERVE_PARENT_ACTIVITY": "1"},
    )

    assert parent.returncode == 0
    assert continuation.returncode == 3
    assert "PARENT_ACTIVE=" in continuation.stdout
    assert not (isolate_guard_root / "active-child").exists()


@pytest.mark.parametrize("activity", ["untracked", "index"])
def test_worktree_untracked_and_index_activity_are_detected(
    isolate_guard_root: Path,
    tmp_path: Path,
    activity: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_guard_module()
    repo = _git_repo(tmp_path / f"worktree-{activity}")
    (repo / "base.txt").write_text("base", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git_commit(repo, "base", "2026-12-01T00:00:00+00:00")
    _git(repo, "switch", "-c", "codex/active-parent")
    _git(repo, "switch", "main")
    worktree = tmp_path / f"checkout-{activity}"
    _git(repo, "worktree", "add", str(worktree), "codex/active-parent")
    for name in ("HEAD", "index", "logs/HEAD"):
        target = Path(_git(worktree, "rev-parse", "--absolute-git-dir")) / name
        old = datetime(2026, 12, 18, 10, 0, tzinfo=TAIPEI).timestamp()
        os.utime(target, (old, old))
    if activity == "untracked":
        activity_file = worktree / "new-untracked.txt"
        activity_file.write_text("working", encoding="utf-8")
        _gitdir = Path(_git(worktree, "rev-parse", "--absolute-git-dir"))
        old = datetime(2026, 12, 18, 10, 0, tzinfo=TAIPEI).timestamp()
        for name in ("HEAD", "index", "logs/HEAD"):
            os.utime(_gitdir / name, (old, old))
        expected_time = FIXED_NOW.timestamp() - 5 * 60
        os.utime(activity_file, (expected_time, expected_time))
    else:
        activity_file = worktree / "staged.txt"
        activity_file.write_text("staged", encoding="utf-8")
        _git(worktree, "add", "staged.txt")
        gitdir = Path(_git(worktree, "rev-parse", "--absolute-git-dir"))
        expected_time = FIXED_NOW.timestamp() - 5 * 60
        os.utime(gitdir / "HEAD", (expected_time - 3600, expected_time - 3600))
        os.utime(gitdir / "logs" / "HEAD", (expected_time - 3600, expected_time - 3600))
        os.utime(gitdir / "index", (expected_time, expected_time))
    owner_path = tmp_path / f"{activity}-owner"
    owner_path.mkdir()
    now = FIXED_NOW
    owner = {
        "code": "active-parent",
        "branch": "codex/active-parent",
        "created_at": "2026-12-18T10:00:00+08:00",
    }
    (owner_path / "owner.json").write_text(json.dumps(owner), encoding="utf-8")
    monkeypatch.setattr(module, "REPOSITORY_ROOT", repo)
    latest, overflow = module._parent_activity(owner_path, isolate_guard_root, now.timestamp())

    assert not overflow
    assert latest >= expected_time
    assert latest > now.timestamp() - 30 * 60


def test_idle_parent_can_be_continued_and_done_parent_only_warns(
    isolate_guard_root: Path,
) -> None:
    old = _run_guard("idle-parent", "--goal", "idle parent goal")
    old_owner_path = isolate_guard_root / "idle-parent" / "owner.json"
    owner = json.loads(old_owner_path.read_text(encoding="utf-8"))
    owner["created_at"] = "2026-12-18T10:00:00+08:00"
    old_owner_path.write_text(json.dumps(owner), encoding="utf-8")
    now = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    if now.date() != datetime(2026, 12, 18).date():
        owner["created_at"] = (now - timedelta(hours=1)).isoformat()
        old_owner_path.write_text(json.dumps(owner), encoding="utf-8")
    idle_continuation = _run_guard(
        "idle-child",
        "--continue-of",
        "idle-parent",
        "--goal",
        "idle child goal",
        extra_env={"TEST_PRESERVE_PARENT_ACTIVITY": "1"},
    )
    done_parent = _run_guard("done-parent", "--goal", "done parent goal")
    done = _run_guard("--finish", "done-parent", "--result", "918")
    done_continuation = _run_guard(
        "done-child",
        "--continue-of",
        "done-parent",
        "--goal",
        "done child goal",
        extra_env={"TEST_PRESERVE_PARENT_ACTIVITY": "1"},
    )

    assert (
        old.returncode
        == idle_continuation.returncode
        == done_parent.returncode
        == done.returncode
        == 0
    )
    assert done_continuation.returncode == 0
    assert "WARN=PARENT_DONE" in done_continuation.stdout


def test_output_activity_scan_limit_is_treated_as_recent_activity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = _load_guard_module()
    monkeypatch.setattr(module, "OUTPUT_SCAN_MAX_FILES", 1)
    output_root = tmp_path / "many-files"
    output_root.mkdir()
    (output_root / "one.txt").write_text("one", encoding="utf-8")
    (output_root / "two.txt").write_text("two", encoding="utf-8")

    latest, overflow = module._output_activity(output_root)

    assert latest is None
    assert overflow


def test_attempt_summary_counts_modes_reasons_and_block_rate(
    isolate_guard_root: Path,
) -> None:
    first = _run_guard("summary-a", "--goal", "summary target a")
    second = _run_guard("summary-b", "--goal", "summary target b")
    blocked = _run_guard("summary-b", "--goal", "summary target b")
    summary = _run_guard("--attempt-summary", "--days", "1")

    assert first.returncode == second.returncode == 0
    assert blocked.returncode == 3
    assert summary.returncode == 0
    assert "MODE claim=3" in summary.stdout
    assert "REASON CLAIMED=2" in summary.stdout
    assert "REASON IDENTIFIER_ACTIVE=1" in summary.stdout
    assert "CLAIMED=2" in summary.stdout
    assert "BLOCKED=1" in summary.stdout
    assert "BLOCKED_RATE=1/3=33.3%" in summary.stdout


def _fixture_epoch() -> float:
    return datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"]).timestamp()


def _set_mtime(path: Path, epoch: float) -> None:
    os.utime(path, (epoch, epoch))


def _write_record(directory: Path, name: str, payload: object, epoch: float) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    record = directory / name
    record.write_text(json.dumps(payload), encoding="utf-8")
    _set_mtime(record, epoch)
    return record


def _claim_with_output(tmp_path: Path, code: str) -> Path:
    output = tmp_path / f"{code}-output"
    claimed = _run_guard(code, "--goal", f"{code} target", "--output-root", str(output))
    assert claimed.returncode == 0, claimed.stderr
    output.mkdir()
    return output


def _backdate_claim(guard_root: Path, code: str) -> None:
    owner_path = guard_root / code / "owner.json"
    owner = json.loads(owner_path.read_text(encoding="utf-8"))
    created = datetime.fromisoformat(owner["created_at"]) - timedelta(hours=1)
    owner["created_at"] = created.isoformat()
    owner_path.write_text(json.dumps(owner), encoding="utf-8")


def _take_over(parent: str, *extra: str) -> subprocess.CompletedProcess[str]:
    return _run_guard(
        "successor",
        "--continue-of",
        parent,
        "--goal",
        "successor target",
        *extra,
        extra_env={"TEST_PRESERVE_PARENT_ACTIVITY": "1"},
    )


def _attempt_records(scratch: Path) -> list[dict[str, object]]:
    return [
        json.loads(line)
        for log in sorted((scratch / "msa-guard-attempts").glob("*.jsonl"))
        for line in log.read_text(encoding="utf-8").splitlines()
    ]


@pytest.mark.parametrize("outcome", [None, "COMPLETED", "PARTIAL", "BLOCKED", "FAILED"])
def test_finish_records_outcome_and_releases_parent_immediately(
    isolate_guard_root: Path,
    tmp_path: Path,
    outcome: str | None,
) -> None:
    output = _claim_with_output(tmp_path, "finished-parent")
    (output / "working.txt").write_text("fresh", encoding="utf-8")
    blocked = _take_over("finished-parent", "--check-only")
    arguments = ["--finish", "finished-parent", "--result", "945"]
    if outcome is not None:
        arguments.extend(["--outcome", outcome])
    finished = _run_guard(*arguments)
    taken = _take_over("finished-parent")

    expected = outcome or "COMPLETED"
    marker = json.loads((isolate_guard_root / "finished-parent" / "DONE").read_text())
    assert blocked.returncode == 3
    assert finished.returncode == 0
    assert (marker["outcome"], marker["reason"]) == (expected, expected.lower())
    assert taken.returncode == 0
    assert "WARN=PARENT_DONE" in taken.stdout


@pytest.mark.parametrize("form", ["number", "url"])
def test_finish_pr_result_without_outcome_defaults_to_completed(
    tmp_path: Path,
    form: str,
) -> None:
    repo = _launcher_repository(tmp_path / "primary")
    value = "946" if form == "number" else "https://github.com/example/project/pull/946"
    claimed = _run_guard_from_stdin(repo, "pr-default", "--goal", "pr default target")
    finished = _run_guard_from_stdin(
        repo, "--finish", "pr-default", "--result", value
    )
    marker_paths = list((repo / ".task-data" / "_scratch").glob("run-guard-*/pr-default/DONE"))

    assert claimed.returncode == 0, claimed.stderr
    assert finished.returncode == 0, finished.stderr
    assert len(marker_paths) == 1
    assert json.loads(marker_paths[0].read_text(encoding="utf-8"))["outcome"] == "COMPLETED"


def test_finish_scratch_result_requires_outcome_and_can_be_retried(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    artifact = tmp_path / "partial-result"
    artifact.mkdir()
    claimed = _run_guard("scratch-retry", "--goal", "scratch retry target")
    missing_outcome = _run_guard(
        "--finish", "scratch-retry", "--result", str(artifact)
    )
    done_path = isolate_guard_root / "scratch-retry" / "DONE"

    assert claimed.returncode == 0
    assert missing_outcome.returncode == 2
    assert not done_path.exists()
    assert "--outcome is required" in missing_outcome.stderr
    for outcome in ("COMPLETED", "PARTIAL", "BLOCKED", "FAILED"):
        assert f"--outcome {outcome}" in missing_outcome.stderr
    retried = _run_guard(
        "--finish", "scratch-retry", "--result", str(artifact), "--outcome", "PARTIAL"
    )
    assert retried.returncode == 0, retried.stderr
    assert json.loads(done_path.read_text(encoding="utf-8"))["outcome"] == "PARTIAL"


def test_same_registered_identifier_wins_before_created_output_path_validation(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    output_parent = isolate_guard_root.parent / "outputs"
    output_parent.mkdir()
    output_root = output_parent / "claimed-output"
    claimed = _run_guard(
        "output-root-duplicate",
        "--goal",
        "output root duplicate target",
        "--output-root",
        str(output_root),
        extra_env={"CODEX_THREAD_ID": "claimant", "CLAUDE_CODE_SESSION_ID": ""},
    )
    output_root.mkdir()
    duplicate = _run_guard(
        "output-root-duplicate",
        "--goal",
        "output root duplicate target",
        "--output-root",
        str(output_root),
        "--check-only",
        extra_env={"CODEX_THREAD_ID": "pasted-prompt", "CLAUDE_CODE_SESSION_ID": ""},
    )

    assert claimed.returncode == 0, claimed.stderr
    assert duplicate.returncode == 3
    assert "DUPLICATE_RUN=" in duplicate.stdout
    assert "WARN=不要執行 --finish。由原登記對話處理。" in duplicate.stdout
    assert "NEXT=" not in duplicate.stdout
    assert "must name a new, non-existent directory" not in duplicate.stderr
    assert not (isolate_guard_root / "output-root-duplicate" / "DONE").exists()


def test_registered_identifier_wins_before_argparse_reports_other_bad_arguments(
    isolate_guard_root: Path,
) -> None:
    claimed = _run_guard("parse-priority", "--goal", "parse priority target")
    duplicate = _run_guard(
        "parse-priority",
        "--goal",
        "parse priority target",
        "--unexpected-option",
    )

    assert claimed.returncode == 0, claimed.stderr
    assert duplicate.returncode == 3
    assert "DUPLICATE_RUN=" in duplicate.stdout
    assert "不要執行 --finish" in duplicate.stdout
    assert "unrecognized arguments" not in duplicate.stderr
    assert not (isolate_guard_root / "parse-priority" / "DONE").exists()


@pytest.mark.parametrize(
    ("owner_env", "other_env"),
    [
        (
            {"CODEX_THREAD_ID": "codex-owner", "CLAUDE_CODE_SESSION_ID": ""},
            {"CODEX_THREAD_ID": "codex-other", "CLAUDE_CODE_SESSION_ID": ""},
        ),
        (
            {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "claude-owner"},
            {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "claude-other"},
        ),
        (
            {"CODEX_THREAD_ID": "codex-owner", "CLAUDE_CODE_SESSION_ID": ""},
            {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "claude-other"},
        ),
    ],
    ids=("codex-to-codex", "claude-to-claude", "codex-to-claude"),
)
def test_finish_rejects_a_different_conversation(
    isolate_guard_root: Path,
    owner_env: dict[str, str],
    other_env: dict[str, str],
) -> None:
    claimed = _run_guard(
        "conversation-owned", "--goal", "conversation finish authorization", extra_env=owner_env
    )
    rejected = _run_guard(
        "--finish",
        "conversation-owned",
        "--result",
        "947",
        extra_env=other_env,
    )

    assert claimed.returncode == 0, claimed.stderr
    assert rejected.returncode == 3
    assert "DUPLICATE_RUN=" in rejected.stdout
    assert "REGISTERED_AT=" in rejected.stdout
    assert "OUTPUT_ROOT=UNSPECIFIED" in rejected.stdout
    assert "不要執行 --finish" in rejected.stdout
    assert not (isolate_guard_root / "conversation-owned" / "DONE").exists()


def _turn_line(trigger: str, started_at: datetime) -> str:
    event = {
        "timestamp": started_at.isoformat(),
        "type": "event_msg",
        "payload": {
            "type": "task_started",
            "turn_attribution": {"turn_trigger": trigger},
        },
    }
    return json.dumps(event) + "\n"


def _resume_fixture_env(
    tmp_path: Path, trigger: str, minutes_ago: int, *, suffix: str = ""
) -> dict[str, str]:
    now = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    sessions_root = tmp_path / "sessions"
    session_path = sessions_root / now.strftime("%Y") / now.strftime("%m") / now.strftime("%d")
    session_path.mkdir(parents=True)
    (session_path / "rollout-2026-12-24T00-00-00-resume-test.jsonl").write_text(
        _turn_line(trigger, now - timedelta(minutes=minutes_ago)) + suffix
    )
    return {
        "CODEX_THREAD_ID": "resume-test",
        "CLAUDE_CODE_SESSION_ID": "",
        "CODEX_SESSIONS_ROOT": str(sessions_root),
    }


def _claim_and_finish(
    code: str, owner_env: dict[str, str], *extra: str, outcome: str = "PARTIAL"
) -> subprocess.CompletedProcess[str]:
    assert _run_guard(code, "--goal", code, extra_env=owner_env).returncode == 0
    return _run_guard(
        "--finish", code, "--result", "1", "--outcome", outcome, *extra, extra_env=owner_env
    )


@pytest.mark.parametrize("trigger", ["resume_interrupted_task", "app_update_resume"])
def test_recent_automatic_resume_blocks_incomplete_finish(
    isolate_guard_root: Path, tmp_path: Path, trigger: str
) -> None:
    owner_env = _resume_fixture_env(tmp_path, trigger, 6)

    rejected = _claim_and_finish("resume-blocked", owner_env)

    assert rejected.returncode == 4
    assert "INCOMPLETE_FINISH_BLOCKED=" in rejected.stdout
    assert f"RESUME_TRIGGER={trigger}" in rejected.stdout
    assert "PROGRESS_PATH=" in rejected.stdout
    assert "NEXT=接著做" in rejected.stdout
    assert not (isolate_guard_root / "resume-blocked" / "DONE").exists()


@pytest.mark.parametrize("outcome", ["BLOCKED", "FAILED"])
def test_recent_resume_blocks_every_incomplete_outcome(tmp_path: Path, outcome: str) -> None:
    owner_env = _resume_fixture_env(tmp_path, "resume_interrupted_task", 6)
    assert _claim_and_finish("outcome", owner_env, outcome=outcome).returncode == 4


def test_recent_resume_keeps_completed_finish(tmp_path: Path) -> None:
    owner_env = _resume_fixture_env(tmp_path, "resume_interrupted_task", 1)
    finished = _claim_and_finish("completed", owner_env, outcome="COMPLETED")
    assert finished.returncode == 0
    assert "INCOMPLETE_FINISH_BLOCKED" not in finished.stdout


def test_recent_resume_allows_owner_stop_request(
    isolate_guard_root: Path, tmp_path: Path
) -> None:
    owner_env = _resume_fixture_env(tmp_path, "app_update_resume", 3)
    finished = _claim_and_finish("owner-stop", owner_env, "--reason", "Owner 要求停止本任務")
    assert finished.returncode == 0
    done = json.loads((isolate_guard_root / "owner-stop" / "DONE").read_text())
    assert done["reason"] == "Owner 要求停止本任務"


@pytest.mark.parametrize(
    "next_step",
    ["在終端機執行 msa_merge 並輸入 y", "合併 PR #12", "接上電源後重開任務"],
)
def test_recent_resume_allows_owner_only_next_step(tmp_path: Path, next_step: str) -> None:
    owner_env = _resume_fixture_env(tmp_path, "resume_interrupted_task", 3)
    finished = _claim_and_finish(
        "owner-step",
        owner_env,
        "--reason",
        "剩下的步驟只有 Owner 能做",
        "--next",
        next_step,
        "--next-by",
        "owner",
    )
    assert finished.returncode == 0


@pytest.mark.parametrize(
    "extra",
    [
        ("--reason", "需要 Owner 看結果"),
        ("--reason", "需要 Owner 看結果", "--next", "看結果", "--next-by", "owner"),
        ("--reason", "Owner 沒有要求停止, 需要 Owner 看結果"),
        ("--reason", "Owner interrupted the active turn"),
        ("--reason", "尚未完成", "--next", "合併最新 main 後推送", "--next-by", "owner"),
        ("--reason", "等待合併", "--next", "合併 PR #12", "--next-by", "agent"),
        ("--next", "合併 PR #12", "--next-by", "owner"),
        ("--reason", "尚未完成", "--next", "清出空間後續跑", "--next-by", "owner"),
        ("--reason", "尚未完成", "--next", "rerun the authorized check", "--next-by", "owner"),
        ("--reason", "尚未完成", "--next", "提供完整比對表", "--next-by", "owner"),
    ],
)
def test_recent_resume_rejects_vague_or_incomplete_owner_exit(
    tmp_path: Path, extra: tuple[str, ...]
) -> None:
    owner_env = _resume_fixture_env(tmp_path, "resume_interrupted_task", 3)
    assert _claim_and_finish("vague", owner_env, *extra).returncode == 4


def test_user_started_turn_does_not_block_incomplete_finish(tmp_path: Path) -> None:
    owner_env = _resume_fixture_env(tmp_path, "composer", 2)
    assert _claim_and_finish("composer-turn", owner_env).returncode == 0


def test_resume_older_than_30_minutes_does_not_block_incomplete_finish(tmp_path: Path) -> None:
    owner_env = _resume_fixture_env(tmp_path, "resume_interrupted_task", 31)
    assert _claim_and_finish("old-resume", owner_env).returncode == 0


def test_missing_codex_record_fails_open_with_warning(tmp_path: Path) -> None:
    owner_env = {
        "CODEX_THREAD_ID": "missing-record",
        "CLAUDE_CODE_SESSION_ID": "",
        "CODEX_SESSIONS_ROOT": str(tmp_path / "missing-sessions"),
    }
    finished = _claim_and_finish("missing-log", owner_env)
    assert finished.returncode == 0
    assert "WARN=CODEX_RESUME_STATUS_UNKNOWN" in finished.stdout


@pytest.mark.parametrize("filler_mib", [1, 3, 7])
def test_turn_start_further_back_than_one_mib_is_still_found(
    tmp_path: Path, filler_mib: int
) -> None:
    filler = '{"type":"response_item"}\n' * (filler_mib * 1024 * 1024 // 25 + 1000)
    owner_env = _resume_fixture_env(tmp_path, "resume_interrupted_task", 2, suffix=filler)
    assert _claim_and_finish("deep-turn", owner_env).returncode == 4


def test_turn_start_beyond_eight_mib_fails_open_with_warning(tmp_path: Path) -> None:
    filler = '{"type":"response_item"}\n' * (9 * 1024 * 1024 // 25)
    owner_env = _resume_fixture_env(tmp_path, "resume_interrupted_task", 2, suffix=filler)
    finished = _claim_and_finish("too-deep", owner_env)
    assert finished.returncode == 0
    assert "WARN=CODEX_RESUME_STATUS_UNKNOWN" in finished.stdout


def test_half_written_last_line_is_ignored(tmp_path: Path) -> None:
    now = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    half = _turn_line("composer", now)[:-4]
    owner_env = _resume_fixture_env(tmp_path, "resume_interrupted_task", 2, suffix=half)
    assert _claim_and_finish("half-line", owner_env).returncode == 4


def test_continued_conversation_log_name_is_still_found(tmp_path: Path) -> None:
    owner_env = _resume_fixture_env(tmp_path, "resume_interrupted_task", 2)
    log = next(Path(owner_env["CODEX_SESSIONS_ROOT"]).glob("*/*/*/*.jsonl"))
    log.rename(log.with_name(f"{log.stem}_segment.jsonl"))
    assert _claim_and_finish("continued-log", owner_env).returncode == 4


def test_claude_incomplete_finish_keeps_legacy_behavior_with_warning() -> None:
    owner_env = {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": "claude-session"}
    finished = _claim_and_finish("claude-finish", owner_env)
    assert finished.returncode == 0
    assert "WARN=CODEX_RESUME_STATUS_UNKNOWN" in finished.stdout


def test_registration_without_conversation_id_keeps_legacy_finish_behavior(
    isolate_guard_root: Path,
) -> None:
    no_id = {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": ""}
    claimed = _run_guard("legacy-owner", "--goal", "legacy owner finish", extra_env=no_id)
    finished = _run_guard(
        "--finish", "legacy-owner", "--result", "948", extra_env=no_id
    )
    owner = json.loads((isolate_guard_root / "legacy-owner" / "owner.json").read_text())
    done = json.loads((isolate_guard_root / "legacy-owner" / "DONE").read_text())

    assert claimed.returncode == 0, claimed.stderr
    assert "conversation_id" not in owner
    assert finished.returncode == 0, finished.stderr
    assert "LEGACY_OWNER_CONVERSATION_ID_MISSING" in finished.stdout
    assert done["result"] == "948"


def test_antigravity_conversation_id_is_saved_when_environment_provides_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ANTIGRAVITY_CONVERSATION_ID", "ag-session-123")
    monkeypatch.delenv("GEMINI_SESSION_ID", raising=False)
    monkeypatch.delenv("CODEX_THREAD_ID", raising=False)
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)

    module = _load_guard_module()
    assert module._conversation_id() == "antigravity:ag-session-123"


def test_finish_without_conversation_id_cannot_close_new_registration(
    isolate_guard_root: Path,
) -> None:
    claimed = _run_guard(
        "no-id-finisher",
        "--goal",
        "finish identity required",
        extra_env={"CODEX_THREAD_ID": "known-owner", "CLAUDE_CODE_SESSION_ID": ""},
    )
    rejected = _run_guard(
        "--finish",
        "no-id-finisher",
        "--result",
        "949",
        extra_env={"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": ""},
    )

    assert claimed.returncode == 0, claimed.stderr
    assert rejected.returncode == 3
    assert "REGISTERED_AT=" in rejected.stdout
    assert not (isolate_guard_root / "no-id-finisher" / "DONE").exists()


def test_finish_for_other_requires_reason(isolate_guard_root: Path) -> None:
    claimed = _run_guard(
        "other-finisher",
        "--goal",
        "explicit other finisher",
        extra_env={"CODEX_THREAD_ID": "owner", "CLAUDE_CODE_SESSION_ID": ""},
    )
    rejected = _run_guard(
        "--finish",
        "other-finisher",
        "--result",
        "950",
        "--finish-for-other",
        extra_env={"CODEX_THREAD_ID": "delegate", "CLAUDE_CODE_SESSION_ID": ""},
    )

    assert claimed.returncode == 0, claimed.stderr
    assert rejected.returncode == 2
    assert "--finish-for-other requires --reason" in rejected.stderr
    assert not (isolate_guard_root / "other-finisher" / "DONE").exists()


def test_claiming_conversation_finishes_and_records_one_conversation_id(
    isolate_guard_root: Path,
) -> None:
    owner_env = {"CODEX_THREAD_ID": "same-conversation", "CLAUDE_CODE_SESSION_ID": ""}
    claimed = _run_guard(
        "same-conversation", "--goal", "same conversation finish", extra_env=owner_env
    )
    finished = _run_guard(
        "--finish", "same-conversation", "--result", "951", extra_env=owner_env
    )
    owner = json.loads((isolate_guard_root / "same-conversation" / "owner.json").read_text())
    done = json.loads((isolate_guard_root / "same-conversation" / "DONE").read_text())

    assert claimed.returncode == 0, claimed.stderr
    assert finished.returncode == 0, finished.stderr
    assert owner["conversation_id"] == "codex:same-conversation"
    assert done["conversation_id"] == "codex:same-conversation"
    assert set(owner).isdisjoint({"CODEX_THREAD_ID", "CLAUDE_CODE_SESSION_ID"})


def test_original_conversation_amends_wrong_done_and_preserves_previous_bytes(
    isolate_guard_root: Path,
) -> None:
    owner_env = {"CODEX_THREAD_ID": "original-owner", "CLAUDE_CODE_SESSION_ID": ""}
    other_env = {"CODEX_THREAD_ID": "other-finisher", "CLAUDE_CODE_SESSION_ID": ""}
    claimed = _run_guard("amend-wrong-done", "--goal", "amend wrong done", extra_env=owner_env)
    other_finished = _run_guard(
        "--finish",
        "amend-wrong-done",
        "--result",
        "952",
        "--finish-for-other",
        "--reason",
        "confirmed cover",
        extra_env=other_env,
    )
    marker = isolate_guard_root / "amend-wrong-done" / "DONE"
    previous_bytes = marker.read_bytes()
    owner_finished = _run_guard(
        "--finish", "amend-wrong-done", "--result", "953", extra_env=owner_env
    )
    current = json.loads(marker.read_text())
    previous_paths = list(marker.parent.glob("DONE.previous-*.json"))

    assert claimed.returncode == 0, claimed.stderr
    assert other_finished.returncode == 0, other_finished.stderr
    assert owner_finished.returncode == 0, owner_finished.stderr
    assert len(previous_paths) == 1
    assert previous_paths[0].read_bytes() == previous_bytes
    assert current["result"] == "953"
    assert current["conversation_id"] == "codex:original-owner"
    assert f"AMENDED_PREVIOUS_DONE={previous_paths[0]}" in owner_finished.stdout


def test_legacy_done_requires_amend_reason_and_archives_previous_marker(
    isolate_guard_root: Path,
) -> None:
    no_id = {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": ""}
    claimed = _run_guard("legacy-amend", "--goal", "legacy amend target", extra_env=no_id)
    wrong_finish = _run_guard(
        "--finish", "legacy-amend", "--result", "954", extra_env=no_id
    )
    marker = isolate_guard_root / "legacy-amend" / "DONE"
    previous_bytes = marker.read_bytes()
    blocked_rewrite = _run_guard(
        "--finish", "legacy-amend", "--result", "955", extra_env=no_id
    )
    amended = _run_guard(
        "--finish",
        "legacy-amend",
        "--result",
        "955",
        "--amend",
        "--reason",
        "correct mistaken result",
        extra_env=no_id,
    )
    archived = list(marker.parent.glob("DONE.previous-*.json"))

    assert claimed.returncode == 0, claimed.stderr
    assert wrong_finish.returncode == 0, wrong_finish.stderr
    assert "ALREADY_DONE=" in blocked_rewrite.stdout
    assert amended.returncode == 0, amended.stderr
    assert len(archived) == 1
    assert archived[0].read_bytes() == previous_bytes
    assert json.loads(marker.read_text())["result"] == "955"


@pytest.mark.parametrize(
    ("result_target", "outcome"),
    [
        ("root", None),
        ("root", "COMPLETED"),
        ("content", None),
        ("content", "FAILED"),
    ],
)
def test_finish_rejects_run_guard_result_without_writing_done(
    isolate_guard_root: Path,
    tmp_path: Path,
    result_target: str,
    outcome: str | None,
) -> None:
    code = f"guard-result-{result_target}-{outcome or 'default'}"
    claimed = _run_guard(code, "--goal", "reject run guard result")
    result = (
        isolate_guard_root
        if result_target == "root"
        else isolate_guard_root / code / "owner.json"
    )
    arguments = ["--finish", code, "--result", str(result)]
    if outcome is not None:
        arguments.extend(["--outcome", outcome])
    rejected = _run_guard(*arguments)

    assert claimed.returncode == 0
    assert rejected.returncode == 2
    assert "occupied folder is not a task result" in rejected.stderr
    assert not (isolate_guard_root / code / "DONE").exists()
    valid_result = tmp_path / "correct-result"
    valid_result.mkdir()
    retry_arguments = ["--finish", code, "--result", str(valid_result), "--outcome"]
    retry_arguments.append(outcome or "PARTIAL")
    retried = _run_guard(*retry_arguments)

    assert retried.returncode == 0, retried.stderr
    assert (isolate_guard_root / code / "DONE").is_file()


def test_finish_warns_when_branched_task_is_completed_without_pr(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    artifact = tmp_path / "branch-result"
    artifact.mkdir()
    claimed = _run_guard(
        "branch-no-pr",
        "--branch",
        "codex/branch-no-pr",
        "--goal",
        "branch without pull request",
    )
    finished = _run_guard(
        "--finish",
        "branch-no-pr",
        "--result",
        str(artifact),
        "--outcome",
        "COMPLETED",
    )
    marker_path = isolate_guard_root / "branch-no-pr" / "DONE"

    assert claimed.returncode == 0
    assert finished is not None
    assert finished.returncode == 0, finished.stderr
    assert "WARN=COMPLETED_WITHOUT_PR" in finished.stdout
    assert json.loads(marker_path.read_text(encoding="utf-8"))["outcome"] == "COMPLETED"


def test_outcome_is_validated_and_only_accepted_with_finish(isolate_guard_root: Path) -> None:
    unknown = _run_guard("--finish", "some-task", "--result", "1", "--outcome", "DONE")
    misplaced = _run_guard("task-a", "--goal", "some target", "--outcome", "BLOCKED")

    assert unknown.returncode == misplaced.returncode == 2
    assert "invalid choice" in unknown.stderr
    assert "--outcome can only be used with --finish" in misplaced.stderr
    assert not isolate_guard_root.exists()


@pytest.mark.parametrize(
    ("name", "key", "status"),
    [
        ("verification.json", "task_code", "BLOCKED"),
        ("verification.json", "code", "PARTIAL"),
        ("verification.json", "task_code", "COMPLETED"),
        ("result.json", "task_code", "FAILED"),
        ("result.json", "code", "ABORTED"),
    ],
)
def test_terminal_record_releases_a_recently_active_parent(
    isolate_guard_root: Path,
    tmp_path: Path,
    name: str,
    key: str,
    status: str,
) -> None:
    output = _claim_with_output(tmp_path, "stopped-parent")
    (output / "partial.txt").write_text("partial", encoding="utf-8")
    record = _write_record(
        output, name, {key: "STOPPED-Parent", "status": status}, _fixture_epoch() + 600
    )
    preview = _take_over("stopped-parent", "--check-only")
    taken = _take_over("stopped-parent")
    second = _run_guard(
        "second-successor",
        "--continue-of",
        "stopped-parent",
        "--goal",
        "successor target",
        extra_env={"TEST_PRESERVE_PARENT_ACTIVITY": "1"},
    )

    basis = f"PARENT_STOPPED={isolate_guard_root / 'stopped-parent'} status={status} "
    assert preview.returncode == taken.returncode == 0
    assert basis + f"evidence={record} written=" in preview.stdout
    assert basis + f"evidence={record} written=" in taken.stdout
    assert "PARENT_ACTIVE=" not in preview.stdout + taken.stdout
    assert second.returncode == 3
    assert "EXISTS=" in second.stdout


@pytest.mark.parametrize(
    "case",
    [
        "no_record",
        "broken_json",
        "not_an_object",
        "other_code",
        "running_status",
        "missing_status",
        "nested_only",
        "symlink",
        "predates_claim",
    ],
)
def test_unusable_terminal_record_keeps_the_parent_active(
    isolate_guard_root: Path,
    tmp_path: Path,
    case: str,
) -> None:
    output = _claim_with_output(tmp_path, "stopped-parent")
    epoch = _fixture_epoch() + 600
    good = {"task_code": "stopped-parent", "status": "BLOCKED"}
    if case != "predates_claim":
        (output / "partial.txt").write_text("partial", encoding="utf-8")
    if case == "broken_json":
        broken = output / "verification.json"
        broken.write_text("{not-json", encoding="utf-8")
        _set_mtime(broken, epoch)
    elif case == "not_an_object":
        _write_record(output, "verification.json", [good], epoch)
    elif case == "other_code":
        _write_record(output, "verification.json", {**good, "task_code": "another-task"}, epoch)
    elif case == "running_status":
        _write_record(output, "verification.json", {**good, "status": "RUNNING"}, epoch)
    elif case == "missing_status":
        _write_record(output, "verification.json", {"task_code": "stopped-parent"}, epoch)
    elif case == "nested_only":
        _write_record(output / "nested", "verification.json", good, epoch)
    elif case == "symlink":
        real = _write_record(tmp_path / "elsewhere", "verification.json", good, epoch)
        (output / "verification.json").symlink_to(real)
    elif case == "predates_claim":
        _write_record(output, "verification.json", good, _fixture_epoch() - 600)

    blocked = _take_over("stopped-parent")

    assert blocked.returncode == 3
    assert "PARENT_ACTIVE=" in blocked.stdout
    assert "PARENT_STOPPED=" not in blocked.stdout
    assert not (isolate_guard_root / "successor").exists()


@pytest.mark.parametrize("later", ["new_file", "newer_running_record", "copy_keeping_old_mtime"])
def test_output_written_after_terminal_record_blocks_takeover(
    isolate_guard_root: Path,
    tmp_path: Path,
    later: str,
) -> None:
    output = _claim_with_output(tmp_path, "stopped-parent")
    _backdate_claim(isolate_guard_root, "stopped-parent")
    written = _fixture_epoch() - 60
    _write_record(
        output, "verification.json", {"code": "stopped-parent", "status": "BLOCKED"}, written
    )
    before = _take_over("stopped-parent", "--check-only")
    if later == "new_file":
        added = output / "log.txt"
        added.write_text("still working", encoding="utf-8")
        _set_mtime(added, written + 5)
    elif later == "newer_running_record":
        running = {"code": "stopped-parent", "status": "RUNNING"}
        _write_record(output, "result.json", running, written + 5)
    else:
        # A copy or clone carries the source mtime; only ctime shows it is new.
        copied = output / "clone.db"
        copied.write_text("copied", encoding="utf-8")
        _set_mtime(copied, written - 600)
    after = _take_over("stopped-parent")

    assert before.returncode == 0 and "PARENT_STOPPED=" in before.stdout
    assert after.returncode == 3 and "PARENT_ACTIVE=" in after.stdout
    assert not (isolate_guard_root / "successor").exists()


def test_idle_parent_output_is_unchanged_by_a_terminal_record(tmp_path: Path) -> None:
    output = _claim_with_output(tmp_path, "idle-stopped-parent")
    record = {"code": "idle-stopped-parent", "status": "BLOCKED"}
    _write_record(output, "verification.json", record, _fixture_epoch())

    preview = _run_guard(
        "successor",
        "--continue-of",
        "idle-stopped-parent",
        "--goal",
        "successor target",
        "--check-only",
    )

    assert preview.returncode == 0
    assert any(line.startswith("FREE_GIB=") for line in preview.stdout.splitlines())
    assert all(
        line.startswith(("CONTINUING=", "CHECK_ONLY=", "FREE_GIB=", "WARN=LOW_SPACE"))
        for line in preview.stdout.splitlines()
    )


def _worktree_parent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    module = _load_guard_module()
    repo = _git_repo(tmp_path / "repo")
    (repo / "base.txt").write_text("base", encoding="utf-8")
    _git(repo, "add", "base.txt")
    _git_commit(repo, "base", "2026-12-01T00:00:00+00:00")
    worktree = tmp_path / "checkout"
    _git(repo, "worktree", "add", "-b", "codex/stopped-parent", str(worktree))
    output = tmp_path / "parent-output"
    output.mkdir()
    owner_path = tmp_path / "stopped-parent"
    owner_path.mkdir()
    created = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"]) - timedelta(hours=2)
    owner = {
        "code": "stopped-parent",
        "branch": "codex/stopped-parent",
        "created_at": created.isoformat(),
        "output_root_path": str(output),
    }
    (owner_path / "owner.json").write_text(json.dumps(owner), encoding="utf-8")
    monkeypatch.setattr(module, "REPOSITORY_ROOT", repo)
    return module, worktree, output, owner_path


def _stop_basis(module: ModuleType, owner_path: Path, guard_root: Path) -> str | None:
    now = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    return module._parent_stopped_basis(owner_path, "stopped-parent", guard_root, now)


@pytest.mark.parametrize(
    "change", ["clean", "untracked", "modified", "staged", "deleted", "renamed"]
)
def test_worktree_changes_made_before_the_terminal_record_do_not_block(
    isolate_guard_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    module, worktree, output, owner_path = _worktree_parent(tmp_path, monkeypatch)
    if change == "untracked":
        (worktree / "new.txt").write_text("new", encoding="utf-8")
    elif change in {"modified", "staged"}:
        (worktree / "base.txt").write_text("changed", encoding="utf-8")
        if change == "staged":
            _git(worktree, "add", "base.txt")
    elif change == "deleted":
        (worktree / "base.txt").unlink()
    elif change == "renamed":
        _git(worktree, "mv", "base.txt", "renamed.txt")
    record = {"task_code": "stopped-parent", "status": "PARTIAL"}
    _write_record(output, "verification.json", record, _fixture_epoch() + 600)

    basis = _stop_basis(module, owner_path, isolate_guard_root)

    assert basis is not None and basis.startswith("status=PARTIAL evidence=")


@pytest.mark.parametrize("change", ["untracked", "staged", "deleted", "reflog", "commit"])
def test_worktree_activity_after_the_terminal_record_blocks(
    isolate_guard_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    module, worktree, output, owner_path = _worktree_parent(tmp_path, monkeypatch)
    written = _fixture_epoch() + 600
    record = {"task_code": "stopped-parent", "status": "BLOCKED"}
    _write_record(output, "verification.json", record, written)
    gitdir = Path(_git(worktree, "rev-parse", "--absolute-git-dir"))
    before = _stop_basis(module, owner_path, isolate_guard_root)

    if change == "untracked":
        added = worktree / "new.txt"
        added.write_text("new", encoding="utf-8")
        _set_mtime(added, written + 5)
    elif change == "staged":
        (worktree / "base.txt").write_text("changed", encoding="utf-8")
        _git(worktree, "add", "base.txt")
        _set_mtime(gitdir / "index", written + 5)
    elif change == "deleted":
        (worktree / "base.txt").unlink()
        _set_mtime(worktree, written + 5)
    elif change == "reflog":
        _set_mtime(gitdir / "logs" / "HEAD", written + 5)
    else:
        # File times stay older than the record; only the commit date is newer.
        (worktree / "base.txt").write_text("changed", encoding="utf-8")
        _git(worktree, "add", "base.txt")
        _git_commit(worktree, "later", "2030-01-01T00:00:00+00:00")

    assert before is not None
    assert _stop_basis(module, owner_path, isolate_guard_root) is None


@pytest.mark.parametrize("staged", [False, True])
def test_index_mtime_counts_only_while_changes_are_staged(
    isolate_guard_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    staged: bool,
) -> None:
    module, worktree, _, owner_path = _worktree_parent(tmp_path, monkeypatch)
    now = _fixture_epoch()
    old, recent = now - 3600, now - 60
    if staged:
        (worktree / "base.txt").write_text("changed", encoding="utf-8")
        _set_mtime(worktree / "base.txt", old)
        _git(worktree, "add", "base.txt")
    gitdir = Path(_git(worktree, "rev-parse", "--absolute-git-dir"))
    _set_mtime(gitdir / "HEAD", old)
    _set_mtime(gitdir / "logs" / "HEAD", old)
    _set_mtime(gitdir / "index", recent)

    latest, overflow = module._parent_activity(owner_path, isolate_guard_root, now)

    assert not overflow
    assert latest == pytest.approx(recent if staged else old, abs=1)


def _launcher_repository(path: Path) -> Path:
    repo = _git_repo(path)
    _git(repo, "remote", "add", "origin", "https://github.com/Example/Project.git")
    (repo / "tools").mkdir()
    (repo / ".task-data" / "_scratch" / "task-output").mkdir(parents=True)
    return repo


def _run_guard_from_stdin(
    repo: Path, *arguments: str, extra_env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    """Run like msa_start: script on stdin, cwd in tools/, no test overrides."""
    environment = os.environ.copy()
    if extra_env is not None:
        environment.update(extra_env)
    environment.pop("MSA_RUN_GUARD_ROOT", None)
    environment.pop("MSA_RUN_GUARD_NOW", None)
    environment["GIT_CONFIG_GLOBAL"] = "/dev/null"
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    script = SCRIPT.read_text(encoding="utf-8").replace(
        "import shutil\n",
        "import shutil\nfrom types import SimpleNamespace\n"
        "shutil.disk_usage = lambda _path: SimpleNamespace(free=4 * 1024**3)\n",
        1,
    )
    return subprocess.run(
        [sys.executable, "-I", "-B", "-", *arguments],
        input=script,
        cwd=repo / "tools",
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )


def test_check_only_from_stdin_works_in_a_synthetic_repository(tmp_path: Path) -> None:
    repo = _launcher_repository(tmp_path / "primary")
    environment = os.environ.copy()
    environment.pop("MSA_RUN_GUARD_ROOT", None)
    environment.pop("MSA_RUN_GUARD_NOW", None)
    environment["GIT_CONFIG_GLOBAL"] = "/dev/null"
    environment["GIT_CONFIG_NOSYSTEM"] = "1"
    script = SCRIPT.read_text(encoding="utf-8")

    result = subprocess.run(
        [sys.executable, "-IB", "-", "stdin-check", "--goal", "stdin check target", "--check-only"],
        input=script,
        cwd=repo / "tools",
        env=environment,
        check=False,
        capture_output=True,
        text=True,
    )

    assert result.returncode == 0, result.stderr
    assert "CHECK_ONLY=" in result.stdout


def _merged_registered_task(
    tmp_path: Path,
    *,
    code: str,
    outcome: str = "PARTIAL",
    with_large_file: bool = False,
    conversation_id: str | None = None,
    finish_conversation_id: str | None = None,
    finish_task: bool = True,
) -> tuple[Path, subprocess.CompletedProcess[str], subprocess.CompletedProcess[str] | None]:
    repo = _launcher_repository(tmp_path / "primary")
    branch = f"codex/{code}"
    registered_conversation = f"conversation-{code}" if conversation_id is None else conversation_id
    conversation = {"CODEX_THREAD_ID": registered_conversation}
    (repo / "base.txt").write_text("base", encoding="utf-8")
    _git(repo, "add", "base.txt")
    base = _git_commit(repo, "base", "2026-12-01T00:00:00+00:00")
    _git(repo, "update-ref", "refs/remotes/origin/main", base)
    _git(repo, "checkout", "-b", branch)
    (repo / "branch.txt").write_text("merged", encoding="utf-8")
    _git(repo, "add", "branch.txt")
    branch_tip = _git_commit(repo, "branch change", "2026-12-02T00:00:00+00:00")
    _git(repo, "update-ref", f"refs/remotes/origin/{branch}", branch_tip)
    _git(repo, "checkout", "main")
    claimed = _run_guard_from_stdin(
        repo, code, "--branch", branch, "--goal", f"{code} goal", extra_env=conversation
    )
    assert claimed.returncode == 0, claimed.stderr
    if with_large_file:
        task_output = next((repo / ".task-data" / "_scratch").glob(f"run-guard-*/{code}"))
        (task_output / "cleanup-candidate.bin").write_bytes(b"x" * (100 * 1024 * 1024 + 1))
    merged = subprocess.run(
        ["git", "merge", "--no-ff", branch, "-m", "merge task branch"],
        cwd=repo,
        env={
            **os.environ,
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_AUTHOR_DATE": "2027-01-03T00:00:00+00:00",
            "GIT_COMMITTER_DATE": "2027-01-03T00:00:00+00:00",
        },
        check=False,
        capture_output=True,
        text=True,
    )
    assert merged.returncode == 0, merged.stderr
    merge_tip = _git(repo, "rev-parse", "HEAD")
    _git(repo, "update-ref", "refs/remotes/origin/main", merge_tip)
    if not finish_task:
        return repo, claimed, None
    caller_conversation = finish_conversation_id or registered_conversation
    finished = _run_guard_from_stdin(
        repo,
        "--finish",
        code,
        "--result",
        "#1234",
        "--outcome",
        outcome,
        extra_env={"CODEX_THREAD_ID": caller_conversation},
    )
    return repo, claimed, finished


@pytest.mark.parametrize("outcome", ["COMPLETED", "PARTIAL"])
def test_finish_writes_record_when_registered_branch_merged_first(
    tmp_path: Path, outcome: str
) -> None:
    code = f"merged-before-finish-{outcome.lower()}"
    repo, claimed, finished = _merged_registered_task(tmp_path, code=code, outcome=outcome)

    assert claimed.returncode == 0
    assert finished is not None
    assert finished.returncode == 0, finished.stderr
    marker = next((repo / ".task-data" / "_scratch").glob(f"run-guard-*/{code}/DONE"))
    record = json.loads(marker.read_text(encoding="utf-8"))
    assert record["result"] == "1234"
    assert record["outcome"] == outcome
    assert record["pr_merged_before_finish"] is True
    assert "FINISHED=" in finished.stdout

    second = _run_guard_from_stdin(
        repo,
        "--finish",
        code,
        "--result",
        "#1234",
        "--outcome",
        "PARTIAL",
        extra_env={"CODEX_THREAD_ID": f"conversation-{code}"},
    )
    assert second.returncode == 0 and "ALREADY_DONE=" in second.stdout
    expected_marker = json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n"
    assert marker.read_text(encoding="utf-8") == expected_marker


def test_merged_finish_requires_registered_conversation_and_keeps_legacy_behavior(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("CLAUDE_CODE_SESSION_ID", raising=False)
    unauthorized_root = tmp_path / "unauthorized"
    unauthorized_root.mkdir()
    unauthorized_repo, _, unauthorized = _merged_registered_task(
        unauthorized_root,
        code="merged-unauthorized",
        finish_conversation_id="other-conversation",
    )
    unauthorized_task = next(
        (unauthorized_repo / ".task-data" / "_scratch").glob(
            "run-guard-*/merged-unauthorized"
        )
    )
    assert unauthorized is not None
    assert unauthorized.returncode == 3
    assert "DUPLICATE_RUN=" in unauthorized.stdout
    assert not (unauthorized_task / "DONE").exists()

    legacy_root = tmp_path / "legacy"
    legacy_root.mkdir()
    legacy_repo, _, legacy = _merged_registered_task(
        legacy_root, code="merged-legacy", conversation_id="", finish_conversation_id=""
    )
    legacy_task = next(
        (legacy_repo / ".task-data" / "_scratch").glob("run-guard-*/merged-legacy")
    )
    assert legacy is not None
    assert legacy.returncode == 0 and "ALREADY_DONE=" in legacy.stdout
    assert not (legacy_task / "DONE").exists()


def test_inferred_merged_claim_still_blocks_duplicate_identifier(
    tmp_path: Path,
) -> None:
    code = "merged-duplicate-claim"
    repo, claimed, not_finished = _merged_registered_task(
        tmp_path, code=code, finish_task=False
    )
    assert claimed.returncode == 0
    assert not_finished is None

    duplicate = _run_guard_from_stdin(
        repo,
        code,
        "--branch",
        f"codex/{code}",
        "--goal",
        f"{code} goal",
        "--check-only",
        extra_env={"CODEX_THREAD_ID": f"conversation-{code}"},
    )

    assert duplicate.returncode == 3
    assert "DUPLICATE_RUN=" in duplicate.stdout
    assert not list((repo / ".task-data" / "_scratch").glob(f"run-guard-*/{code}/DONE"))


def test_finish_scans_and_lists_large_files_after_branch_was_merged(tmp_path: Path) -> None:
    repo, _, finished = _merged_registered_task(
        tmp_path, code="merged-large-file", with_large_file=True
    )
    assert finished is not None
    assert finished.returncode == 0, finished.stderr
    marker = next((repo / ".task-data" / "_scratch").glob("run-guard-*/merged-large-file/DONE"))
    record = json.loads(marker.read_text(encoding="utf-8"))
    assert len(record["large_files"]) == 1
    assert record["large_files"][0]["relative_path"] == "cleanup-candidate.bin"
    output = marker.parent
    lists = list(output.glob("owner-delete-list.txt"))
    assert len(lists) == 1
    assert "cleanup-candidate.bin" in lists[0].read_text(encoding="utf-8")


@pytest.mark.parametrize(
    "form", ["number", "hash", "url", "url_slash", "absolute_path", "relative_path"]
)
def test_finish_accepts_each_result_form_when_launched_from_tools(
    tmp_path: Path,
    form: str,
) -> None:
    repo = _launcher_repository(tmp_path / "primary")
    output = repo / ".task-data" / "_scratch" / "task-output"
    value = {
        "number": "945",
        "hash": "#945",
        "url": "https://github.com/example/project/pull/945",
        "url_slash": "https://github.com/Example/Project/pull/945/",
        "absolute_path": str(output),
        "relative_path": ".task-data/_scratch/task-output",
    }[form]
    claimed = _run_guard_from_stdin(repo, "stdin-task", "--goal", "stdin target")
    arguments = ["--finish", "stdin-task", "--result", value]
    if form.endswith("path"):
        arguments.extend(["--outcome", "COMPLETED"])
    finished = _run_guard_from_stdin(repo, *arguments)

    assert claimed.returncode == 0, claimed.stderr
    assert finished.returncode == 0, finished.stderr
    [marker] = (repo / ".task-data" / "_scratch").glob("run-guard-*/stdin-task/DONE")
    expected = str(output.resolve()) if form.endswith("path") else "945"
    assert json.loads(marker.read_text(encoding="utf-8"))["result"] == expected


@pytest.mark.parametrize(
    "value",
    [
        "not-a-result",
        "0",
        "#0",
        "##12",
        "https://github.com/other/project/pull/945",
        "https://github.com/example/project/issues/945",
        "/",
    ],
)
def test_rejected_result_lists_accepted_forms_and_is_logged(tmp_path: Path, value: str) -> None:
    repo = _launcher_repository(tmp_path / "primary")
    claimed = _run_guard_from_stdin(repo, "stdin-task", "--goal", "stdin target")
    rejected = _run_guard_from_stdin(repo, "--finish", "stdin-task", "--result", value)

    scratch = repo / ".task-data" / "_scratch"
    last = _attempt_records(scratch)[-1]
    assert claimed.returncode == 0, claimed.stderr
    assert rejected.returncode == 2
    for accepted in ("123 or '#123'", "/pull/123", "existing path under .task-data/_scratch"):
        assert accepted in rejected.stderr
    assert not list(scratch.glob("run-guard-*/stdin-task/DONE"))
    assert last["reason"] == "ARG_ERROR"
    detail = last["detail"]
    assert isinstance(detail, str)
    assert detail.startswith("ERROR=--result must be") and len(detail) <= 300


def test_attempt_detail_keeps_the_original_failure_text(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    claimed = _run_guard("detail-task", "--goal", "detail target")
    missing_result = _run_guard("--finish", "detail-task")
    unknown = _run_guard("--finish", "nobody", "--result", "1")
    duplicate = _run_guard("detail-task", "--goal", "detail target")
    oversized = _run_guard("detail-task", "--" + "x" * 500)

    details = [record["detail"] for record in _attempt_records(tmp_path)]
    assert claimed.returncode == 0
    assert missing_result.returncode == unknown.returncode == 2
    assert oversized.returncode == 3
    assert duplicate.returncode == 3
    assert "--finish requires --result" in missing_result.stderr
    assert details[0] is None
    assert details[1] == "--finish requires --result"
    assert details[2] == "NOT_FOUND=nobody"
    assert details[3] == f"EXISTS={isolate_guard_root / 'detail-task'}"
    assert details[4] == f"EXISTS={isolate_guard_root / 'detail-task'}"


def test_done_markers_and_attempt_records_without_new_fields_stay_readable(
    isolate_guard_root: Path,
    tmp_path: Path,
) -> None:
    no_id = {"CODEX_THREAD_ID": "", "CLAUDE_CODE_SESSION_ID": ""}
    claimed = _run_guard("legacy-parent", "--goal", "legacy target", extra_env=no_id)
    legacy_done = {
        "code": "legacy-parent",
        "finished_at": os.environ["MSA_RUN_GUARD_NOW"],
        "result": "915",
        "reason": "completed",
    }
    (isolate_guard_root / "legacy-parent" / "DONE").write_text(
        json.dumps(legacy_done), encoding="utf-8"
    )
    day = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])
    log = tmp_path / "msa-guard-attempts" / f"{day:%Y%m%d}.jsonl"
    with log.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps({"mode": "claim", "reason": "CLAIMED"}) + "\n")
    again = _run_guard("--finish", "legacy-parent", "--result", "916", extra_env=no_id)
    taken = _take_over("legacy-parent")
    summary = _run_guard("--attempt-summary", "--days", "1", extra_env=no_id)

    assert claimed.returncode == 0
    assert again.returncode == 0 and "ALREADY_DONE=" in again.stdout
    assert taken.returncode == 0 and "WARN=PARENT_DONE" in taken.stdout
    assert summary.returncode == 0
    assert "REASON CLAIMED=3" in summary.stdout


@pytest.mark.parametrize(
    ("free_bytes", "free_text", "warns"),
    [
        (4 * 1024**3, "4.00", False),
        (2 * 1024**3, "2.00", True),
        (3 * 1024**3, "3.00", False),
        (None, "UNKNOWN", False),
    ],
)
def test_start_and_check_only_report_injected_free_space(
    isolate_guard_root: Path,
    free_bytes: int | None,
    free_text: str,
    warns: bool,
) -> None:
    injected = "UNKNOWN" if free_bytes is None else str(free_bytes)
    arguments = ("space-task", "--goal", "space tracking")
    preview = _run_guard(
        *arguments,
        "--check-only",
        extra_env={"MSA_RUN_GUARD_FREE_BYTES": injected},
    )
    assert not (isolate_guard_root / "space-task").exists()
    claimed = _run_guard(*arguments, extra_env={"MSA_RUN_GUARD_FREE_BYTES": injected})

    assert preview.returncode == claimed.returncode == 0
    assert f"FREE_GIB={free_text}" in preview.stdout
    assert f"FREE_GIB={free_text}" in claimed.stdout
    warning = "WARN=LOW_SPACE 測試與正式庫複本需要 3 GiB\uFF0C請先請 Owner 清空間"
    assert (warning in preview.stdout) is warns
    assert (warning in claimed.stdout) is warns
    assert (isolate_guard_root / "space-task").is_dir()
    owner = json.loads((isolate_guard_root / "space-task" / "owner.json").read_text())
    assert owner["free_bytes_at_start"] == free_bytes


def test_finish_records_free_space_and_marks_delta_as_machine_wide(
    isolate_guard_root: Path,
) -> None:
    start_bytes = 5 * 1024**3
    finish_bytes = 2 * 1024**3 + 256 * 1024**2
    claimed = _run_guard(
        "space-finish",
        "--goal",
        "space finish tracking",
        extra_env={"MSA_RUN_GUARD_FREE_BYTES": str(start_bytes)},
    )
    finished = _run_guard(
        "--finish",
        "space-finish",
        "--result",
        "951",
        extra_env={"MSA_RUN_GUARD_FREE_BYTES": str(finish_bytes)},
    )

    owner = json.loads((isolate_guard_root / "space-finish" / "owner.json").read_text())
    done = json.loads((isolate_guard_root / "space-finish" / "DONE").read_text())
    assert claimed.returncode == 0 and "FREE_GIB=5.00" in claimed.stdout
    assert finished.returncode == 0
    assert done["free_bytes_at_finish"] == finish_bytes
    assert "FREE_GIB=2.25" in finished.stdout
    assert (
        "FREE_GIB_DELTA=-2.75 FREE_BYTES_DELTA=-2952790016 "
        "(全機差值\uFF0C不等於本任務用量)"
    ) in finished.stdout
    assert owner["free_bytes_at_start"] == start_bytes


def test_finish_unknown_space_and_legacy_start_field_remain_nonblocking(
    isolate_guard_root: Path,
) -> None:
    claimed = _run_guard("legacy-space", "--goal", "legacy free space")
    owner_path = isolate_guard_root / "legacy-space" / "owner.json"
    owner = json.loads(owner_path.read_text())
    owner.pop("free_bytes_at_start")
    owner_path.write_text(json.dumps(owner), encoding="utf-8")

    finished = _run_guard(
        "--finish",
        "legacy-space",
        "--result",
        "952",
        extra_env={"MSA_RUN_GUARD_FREE_BYTES": "UNKNOWN"},
    )
    done = json.loads((isolate_guard_root / "legacy-space" / "DONE").read_text())

    assert claimed.returncode == finished.returncode == 0
    assert done["free_bytes_at_finish"] is None
    assert "FREE_GIB=UNKNOWN" in finished.stdout
    assert "FREE_GIB_DELTA=UNKNOWN FREE_BYTES_DELTA=UNKNOWN" in finished.stdout


def _create_sparse_file(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        stream.truncate(size)


def test_large_file_scan_classifies_boundary_merge_symlink_and_keep(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    module = _load_guard_module()
    monkeypatch.setattr(module.time, "monotonic", lambda: 0.0)
    output_root = tmp_path / "scratch" / "task-output"
    output_root.mkdir(parents=True)
    large_bytes = 100 * 1024**2
    _create_sparse_file(output_root / "under-limit.bin", large_bytes - 1)
    _create_sparse_file(output_root / "clear.bin", large_bytes)
    _create_sparse_file(output_root / "keep.bin", large_bytes)
    _create_sparse_file(output_root / "pending" / "merge.bin", large_bytes)
    (output_root / "pending" / "MERGE_PENDING.json").write_text("{}\n", encoding="utf-8")
    outside = tmp_path / "outside.bin"
    _create_sparse_file(outside, large_bytes)
    (output_root / "linked.bin").symlink_to(outside)

    found = module._scan_large_files(
        output_root,
        scratch_root=output_root.parent,
        keep_reasons={"keep.bin": "needed for owner comparison"},
    )

    assert found == [
        {
            "relative_path": "clear.bin",
            "bytes": large_bytes,
            "classification": "CLEAR_CANDIDATE",
            "keep_reason": None,
        },
        {
            "relative_path": "keep.bin",
            "bytes": large_bytes,
            "classification": "RETAINED",
            "keep_reason": "needed for owner comparison",
        },
        {
            "relative_path": "pending/merge.bin",
            "bytes": large_bytes,
            "classification": "WAITING_MERGE",
            "keep_reason": None,
        },
    ]


def test_small_file_summary_groups_by_top_directory_and_preserves_protection(
    tmp_path: Path,
) -> None:
    module = _load_guard_module()
    output_root = tmp_path / "scratch" / "task"
    output_root.mkdir(parents=True)
    for name in ("parts/a", "parts/nested/b", "parts/nested/kept"):
        _create_sparse_file(output_root / name, 40 * 1024**2)
    _create_sparse_file(output_root / "pending" / "piece", 50 * 1024**2)
    (output_root / "pending" / "MERGE_PENDING.json").write_bytes(b"{}")
    _create_sparse_file(output_root / "large", 100 * 1024**2)
    (output_root / "outside-link").symlink_to(tmp_path)
    summary: dict[str, object] = {}

    found = module._scan_large_files(
        output_root,
        scratch_root=output_root.parent,
        keep_reasons={"parts/nested/kept": "keep"},
        small_file_summary=summary,
    )

    assert [item["relative_path"] for item in found] == ["large"]
    assert summary["file_count"] == 5
    assert summary["logical_bytes"] == 170 * 1024**2 + 2
    groups = {
        (g["directory"], g["classification"]): g
        for g in cast(list[dict[str, object]], summary["groups"])
    }
    assert groups[("parts", "UNREVIEWED")]["logical_bytes"] == 80 * 1024**2
    assert groups[("parts", "RETAINED")]["files"] == 1
    assert groups[("pending", "WAITING_MERGE")]["logical_bytes"] == 50 * 1024**2 + 2
    assert summary["remaining_groups"] == 0


def test_small_file_summary_bounds_groups_without_losing_totals(tmp_path: Path) -> None:
    module = _load_guard_module()
    root = tmp_path / "scratch" / "task"
    root.mkdir(parents=True)
    for index in range(25):
        _create_sparse_file(root / f"group-{index:02}" / "piece", index + 1)
    summary: dict[str, object] = {}

    module._scan_large_files(
        root, scratch_root=root.parent, keep_reasons={}, small_file_summary=summary
    )

    groups = cast(list[dict[str, object]], summary["groups"])
    assert len(groups) == 20
    assert summary["remaining_groups"] == 5
    assert summary["file_count"] == 25
    assert summary["logical_bytes"] == sum(range(1, 26))
    assert groups[0]["directory"] == "group-24"


def test_finish_reports_small_files_without_adding_them_to_delete_list(
    isolate_guard_root: Path,
) -> None:
    output_root = isolate_guard_root.parent / "small-output"
    claimed = _run_guard(
        "finish-small-output", "--goal", "small files summary", "--output-root", str(output_root)
    )
    output_root.mkdir()
    for index in range(4):
        _create_sparse_file(output_root / "pieces" / f"piece-{index}", 30 * 1024**2)
    finished = _run_guard("--finish", "finish-small-output", "--result", "987")
    done = json.loads((isolate_guard_root / "finish-small-output" / "DONE").read_text())

    assert claimed.returncode == finished.returncode == 0
    assert done["large_files"] == []
    assert done["small_files"]["file_count"] == 4
    assert done["small_files"]["logical_bytes"] == 120 * 1024**2
    assert done["small_files"]["groups"][0]["classification"] == "UNREVIEWED"
    assert "SMALL_FILES count=4" in finished.stdout
    assert not (output_root / "owner-delete-list.txt").exists()


@pytest.mark.parametrize("failure", ["timeout", "missing", "permission"])
def test_finish_scan_failures_keep_done_readable_and_exit_zero(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    module = _load_guard_module()
    run_guard_root = tmp_path / "run-guard-20261221"
    task_path = run_guard_root / f"finish-{failure}"
    task_path.mkdir(parents=True)
    output_root = tmp_path / "missing-output" if failure == "missing" else tmp_path / "output"
    if failure != "missing":
        output_root.mkdir()
    (task_path / "owner.json").write_text(
        json.dumps({"code": f"finish-{failure}", "output_root_path": str(output_root)}),
        encoding="utf-8",
    )
    monkeypatch.setenv(module.ROOT_OVERRIDE_ENV, str(run_guard_root))
    monkeypatch.setenv(module.TEST_FREE_BYTES_OVERRIDE_ENV, str(4 * 1024**3))
    if failure == "timeout":
        clock_values = iter((0.0, module.LARGE_FILE_SCAN_TIMEOUT_SECONDS))
        monkeypatch.setattr(module.time, "monotonic", lambda: next(clock_values))
    elif failure == "permission":
        original_scandir = module.os.scandir

        def deny_output_root(directory: str | os.PathLike[str]) -> Any:
            if Path(directory) == output_root:
                raise PermissionError("injected scan denial")
            return original_scandir(directory)

        monkeypatch.setattr(module.os, "scandir", deny_output_root)

    args = type(
        "FinishArgs",
        (),
        {
            "finish": f"finish-{failure}",
            "result": "987",
            "outcome": "COMPLETED",
            "finish_for_other": False,
            "amend": False,
            "reason": None,
            "next": None,
            "next_by": None,
            "keep": None,
        },
    )()
    exit_code = module._finish(args, [run_guard_root], FIXED_NOW)
    output = capsys.readouterr().out
    done = json.loads((task_path / "DONE").read_text(encoding="utf-8"))

    assert exit_code == 0
    assert done["code"] == f"finish-{failure}"
    assert done["outcome"] == "COMPLETED"
    assert done["large_files"] == []
    assert "small_files" not in done
    assert sum(line.startswith("WARN=large-file scan failed:") for line in output.splitlines()) == 1


def test_finish_keep_argument_is_repeatable_and_lists_only_clear_candidates(
    isolate_guard_root: Path,
) -> None:
    output_root = isolate_guard_root.parent / "large-output"
    claimed = _run_guard(
        "finish-large-output",
        "--goal",
        "scan large output files",
        "--output-root",
        str(output_root),
    )
    output_root.mkdir()
    large_bytes = 100 * 1024**2
    _create_sparse_file(output_root / "clear.bin", large_bytes)
    _create_sparse_file(output_root / "keep.bin", large_bytes)
    finished = _run_guard(
        "--finish",
        "finish-large-output",
        "--result",
        "988",
        "--keep",
        "keep.bin=owner needs this file",
        "--keep",
        "not-present.bin=second keep reason",
    )
    done = json.loads((isolate_guard_root / "finish-large-output" / "DONE").read_text())

    assert claimed.returncode == 0
    assert finished.returncode == 0
    assert done["large_files"] == [
        {
            "relative_path": "clear.bin",
            "bytes": large_bytes,
            "classification": "CLEAR_CANDIDATE",
            "keep_reason": None,
        },
        {
            "relative_path": "keep.bin",
            "bytes": large_bytes,
            "classification": "RETAINED",
            "keep_reason": "owner needs this file",
        },
    ]
    assert (output_root / "owner-delete-list.txt").read_text(encoding="utf-8") == (
        f"{output_root / 'clear.bin'}\n"
    )
    lines = finished.stdout.splitlines()
    preview_index = lines.index("OWNER_DELETE_PREVIEW")
    execute_index = lines.index("OWNER_DELETE_EXECUTE (Owner only)")
    assert lines[preview_index + 1].startswith("cd ")
    assert " && " in lines[preview_index + 1]
    assert "--from-list" in lines[preview_index + 1]
    assert "--execute --from-list" in lines[execute_index + 1]


def test_disk_usage_read_failure_returns_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    module = _load_guard_module()
    monkeypatch.delenv("MSA_RUN_GUARD_FREE_BYTES", raising=False)

    def fail_disk_usage(_path: Path) -> Any:
        raise PermissionError("injected disk usage failure")

    monkeypatch.setattr(module.shutil, "disk_usage", fail_disk_usage)

    assert module._read_free_bytes() is None


def _age_git_activity(worktree: Path, epoch: float) -> None:
    gitdir = Path(_git(worktree, "rev-parse", "--absolute-git-dir"))
    for path in (gitdir / "HEAD", gitdir / "logs" / "HEAD", gitdir / "index"):
        _set_mtime(path, epoch)


def test_deleted_worktree_file_older_than_idle_threshold_does_not_block(
    isolate_guard_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, worktree, _, owner_path = _worktree_parent(tmp_path, monkeypatch)
    # A test cannot backdate ctime, so "now" moves ahead of the real deletion instead.
    now = int(_fixture_epoch()) + 2 * 3600
    old = now - 31 * 60
    _age_git_activity(worktree, old)
    (worktree / "base.txt").unlink()
    _set_mtime(worktree, old)

    block = module._parent_idle_block(
        owner_path, isolate_guard_root, datetime.fromtimestamp(now, tz=TAIPEI)
    )

    assert block is None


@pytest.mark.parametrize("change", ["deleted", "directory", "staged_deleted", "renamed", "moved"])
def test_recent_worktree_delete_and_rename_activity_blocks_idle_takeover(
    isolate_guard_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    change: str,
) -> None:
    module, worktree, _, owner_path = _worktree_parent(tmp_path, monkeypatch)
    old = _fixture_epoch() - 31 * 60
    nested = worktree / "nested"
    if change == "directory":
        nested.mkdir()
        (nested / "tracked.txt").write_text("tracked", encoding="utf-8")
        _git(worktree, "add", "nested/tracked.txt")
        _git_commit(worktree, "nested file", "2026-12-01T00:01:00+00:00")
    _set_mtime(worktree / "base.txt", old)
    _set_mtime(worktree, old)
    _age_git_activity(worktree, old)
    if change == "directory":
        shutil.rmtree(nested)
    elif change == "renamed":
        _git(worktree, "mv", "base.txt", "renamed.txt")
    elif change == "moved":
        (worktree / "base.txt").rename(worktree / "renamed.txt")
    else:
        (worktree / "base.txt").unlink()
        if change == "staged_deleted":
            _git(worktree, "add", "base.txt")
    now_datetime = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])

    block = module._parent_idle_block(owner_path, isolate_guard_root, now_datetime)

    assert block is not None and block.startswith("PARENT_ACTIVE=")


def test_recent_deletion_blocks_when_the_directory_mtime_was_set_back(
    isolate_guard_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module, worktree, _, owner_path = _worktree_parent(tmp_path, monkeypatch)
    old = _fixture_epoch() - 24 * 3600
    _age_git_activity(worktree, old)
    (worktree / "base.txt").unlink()
    # `rsync -a --delete` leaves the directory with its source mtime like this.
    _set_mtime(worktree, old)
    now_datetime = datetime.fromisoformat(os.environ["MSA_RUN_GUARD_NOW"])

    block = module._parent_idle_block(owner_path, isolate_guard_root, now_datetime)

    assert block is not None and block.startswith("PARENT_ACTIVE=")


@pytest.mark.parametrize(("age_seconds", "blocked"), [(1799, True), (1800, False)])
def test_deleted_file_idle_threshold_boundary(
    isolate_guard_root: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    age_seconds: int,
    blocked: bool,
) -> None:
    module, worktree, _, owner_path = _worktree_parent(tmp_path, monkeypatch)
    now = int(_fixture_epoch()) + 2 * 3600
    old = now - age_seconds
    _age_git_activity(worktree, old - 60)
    (worktree / "base.txt").unlink()
    _set_mtime(worktree, old)

    result = module._parent_idle_block(
        owner_path, isolate_guard_root, datetime.fromtimestamp(now, tz=TAIPEI)
    )

    assert (result is not None) is blocked


def test_finish_clone_release_is_owner_scoped_and_failure_is_nonfatal(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    own = scratch / "owned.sqlite3"
    other = scratch / "other.sqlite3"
    own_sidecar = Path(f"{own}{msa_scratch_clone_guard._HOLDER_SUFFIX}")  # pyright: ignore[reportPrivateUsage]
    other_sidecar = Path(f"{other}{msa_scratch_clone_guard._HOLDER_SUFFIX}")  # pyright: ignore[reportPrivateUsage]
    own_sidecar.write_text(json.dumps({"holder": "finished-task"}), encoding="utf-8")
    other_sidecar.write_text(json.dumps({"holder": "another-task"}), encoding="utf-8")
    attempted: list[tuple[Path, str]] = []

    def failed(clone: Path, holder: str, *, keep: bool) -> int:
        assert keep is False
        attempted.append((clone, holder))
        return 2

    monkeypatch.setattr(msa_scratch_clone_guard, "_release_cli", failed)
    run_guard_module._release_finished_task_clones(  # pyright: ignore[reportPrivateUsage]
        scratch, "finished-task"
    )
    output = capsys.readouterr().out
    assert attempted == [(own, "finished-task")]
    assert "OWNED_CLONES_PENDING=1" in output
    assert "CLONE_RELEASE_RESULT=" in output and "exit=2" in output


def test_finish_releases_only_owned_clone_and_succeeds_when_release_fails(
    tmp_path: Path,
    isolate_guard_root: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    code = "finish-clone-release-e2e"
    registered = _run_guard(code, "--goal", "synthetic finish clone release")
    assert registered.returncode == 0

    own_clone = tmp_path / "owned.sqlite3"
    other_clone = tmp_path / "other.sqlite3"
    own_sidecar = Path(f"{own_clone}{msa_scratch_clone_guard._HOLDER_SUFFIX}")  # pyright: ignore[reportPrivateUsage]
    other_sidecar = Path(f"{other_clone}{msa_scratch_clone_guard._HOLDER_SUFFIX}")  # pyright: ignore[reportPrivateUsage]
    own_sidecar.write_text(json.dumps({"holder": code}), encoding="utf-8")
    other_sidecar.write_text(json.dumps({"holder": "unrelated-task"}), encoding="utf-8")
    attempted: list[tuple[Path, str]] = []

    def failed(clone: Path, holder: str, *, keep: bool) -> int:
        assert keep is False
        attempted.append((clone, holder))
        return 2

    monkeypatch.setattr(msa_scratch_clone_guard, "_release_cli", failed)
    monkeypatch.setattr(
        sys, "argv", ["msa_start", "--finish", code, "--result", "951"]
    )
    with pytest.raises(SystemExit) as finished:
        run_guard_module.main()
    output = capsys.readouterr().out
    assert finished.value.code == 0
    assert attempted == [(own_clone, code)]
    assert "FINISHED=" in output
    assert "OWNED_CLONES_PENDING=1" in output
    assert "CLONE_RELEASE_RESULT=" in output and "exit=2" in output
    assert own_sidecar.exists() and other_sidecar.exists()
