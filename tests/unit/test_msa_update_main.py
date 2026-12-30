from __future__ import annotations

import io
import json
import os
import pty
import select
import shutil
import subprocess
import sys
import time
from collections.abc import Sequence
from contextlib import suppress
from pathlib import Path
from typing import TextIO

import pytest
from tools import msa_delete, msa_update_main

ROOT = Path(__file__).resolve().parents[2]
UPDATE_MAIN_SOURCE = ROOT / "tools" / "msa_update_main.py"
MERGE_RUNTIME_SOURCE = ROOT / "tools" / "msa_merge_runtime.py"
PROCESS_LINE = "pid=123 type=python cwd=/synthetic/main command=python worker.py"
SOURCE_UNCHANGED = "src/ 未改動：列出的程序不會載入新的 lottolab 程式碼"  # noqa: RUF001
SOURCE_CHANGED = "src/ 有 1 個檔案改動：背景程序之後若載入新模組，可能混用新舊程式碼"  # noqa: RUF001


class InteractiveStringIO(io.StringIO):
    def isatty(self) -> bool:
        return True


@pytest.fixture(autouse=True)
def isolate_git_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "gitconfig"))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.delenv("GIT_CONFIG_COUNT", raising=False)
    monkeypatch.delenv("GIT_CONFIG_PARAMETERS", raising=False)


def git(*args: str, cwd: Path) -> str:
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, check=True)
    return result.stdout.strip()


def init_repo(
    tmp_path: Path, extra_files: dict[str, str] | None = None
) -> tuple[Path, Path]:
    origin = tmp_path / "origin.git"
    seed = tmp_path / "seed"
    primary = tmp_path / "primary"
    git("init", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    git("init", "-b", "main", str(seed), cwd=tmp_path)
    (seed / "tools").mkdir()
    shutil.copyfile(UPDATE_MAIN_SOURCE, seed / "tools" / "msa_update_main.py")
    shutil.copyfile(MERGE_RUNTIME_SOURCE, seed / "tools" / "msa_merge_runtime.py")
    (seed / "tools" / "blocked_worker.py").write_text(
        "import time\ntime.sleep(60)\n", encoding="utf-8"
    )
    (seed / "tools" / "protected_paths.txt").write_text("", encoding="utf-8")
    (seed / "tracked.txt").write_text("base\n", encoding="utf-8")
    for name, content in (extra_files or {}).items():
        target = seed / name
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    git("config", "user.name", "synthetic", cwd=seed)
    git("config", "user.email", "synthetic@example.invalid", cwd=seed)
    git("add", ".", cwd=seed)
    git("commit", "-m", "base", cwd=seed)
    git("remote", "add", "origin", str(origin), cwd=seed)
    git("push", "-u", "origin", "HEAD:refs/heads/main", cwd=seed)
    git("clone", str(origin), str(primary), cwd=tmp_path)
    return primary, seed


def advance_origin(seed: Path, files: dict[str, str], *, message: str) -> None:
    for filename, contents in files.items():
        target = seed / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(contents, encoding="utf-8")
    git("add", ".", cwd=seed)
    git("commit", "-m", message, cwd=seed)
    git("push", "origin", "HEAD:refs/heads/main", cwd=seed)


def install_process_detector(monkeypatch: pytest.MonkeyPatch) -> None:
    def processes(_main_checkout: Path) -> list[msa_update_main.ProcessAssessment]:
        return [
            msa_update_main.ProcessAssessment(
                123, "python", "在用主 checkout 的程式", "synthetic main checkout script"
            )
        ]

    monkeypatch.setattr(msa_update_main, "inspect_processes", processes)

    def no_notification(_message: str) -> None:
        return None

    monkeypatch.setattr(msa_update_main, "send_macos_notification", no_notification)


def run_update(
    primary: Path,
    stdin: io.StringIO,
    stdout: io.StringIO,
    argv: tuple[str, ...] = (),
) -> int:
    return msa_update_main.main(
        argv=argv,
        script_path=primary / "tools" / "msa_update_main.py",
        stdin=stdin,
        stdout=stdout,
    )


def _worktree_bytes(root: Path) -> dict[str, bytes]:
    return {
        str(path.relative_to(root)): path.read_bytes()
        for path in root.rglob("*")
        if path.is_file() and ".git" not in path.relative_to(root).parts
    }


def _clean_checkout(root: Path) -> bool:
    return msa_update_main._clean_checkout(root)  # pyright: ignore[reportPrivateUsage]


def _dirty_checkout_with_committed_content(
    tmp_path: Path,
) -> Path:
    primary, seed = init_repo(tmp_path)
    advance_origin(seed, {"tracked.txt": "known content\n"}, message="known content")
    git("fetch", "origin", cwd=primary)
    (primary / "tracked.txt").write_text("known content\n", encoding="utf-8")
    return primary


def test_dirty_checkout_lists_committed_content_and_safe_restore_without_writing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary = _dirty_checkout_with_committed_content(tmp_path)
    before = _worktree_bytes(primary)

    assert not _clean_checkout(primary)

    output = capsys.readouterr().err
    assert "tracked.txt: 狀態  M; 內容已在提交" in output
    assert "(分支 " in output
    assert "git restore --source=" in output
    assert _worktree_bytes(primary) == before


def test_partial_content_match_prints_no_restore_commands_and_does_not_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary = _dirty_checkout_with_committed_content(tmp_path)
    (primary / "only-here.txt").write_text("private local bytes\n", encoding="utf-8")
    before = _worktree_bytes(primary)

    assert not _clean_checkout(primary)

    output = capsys.readouterr().err
    assert "tracked.txt: 狀態  M; 內容已在提交" in output
    assert "only-here.txt: 狀態 ??; 內容只在這裡" in output
    assert "git restore" not in output
    assert "No restore or deletion commands printed" in output
    assert _worktree_bytes(primary) == before


def test_untracked_content_is_reported_as_only_here_without_writing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, _seed = init_repo(tmp_path)
    (primary / "new-file.txt").write_bytes(b"untracked bytes\x00\xff")
    before = _worktree_bytes(primary)

    assert not _clean_checkout(primary)

    output = capsys.readouterr().err
    assert "new-file.txt: 狀態 ??; 內容只在這裡" in output
    assert "git restore" not in output
    assert _worktree_bytes(primary) == before


def test_clean_checkout_has_no_new_output_and_does_not_write(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    primary, _seed = init_repo(tmp_path)
    before = _worktree_bytes(primary)

    assert _clean_checkout(primary)

    assert capsys.readouterr().err == ""
    assert _worktree_bytes(primary) == before


def make_recent_merge(primary: Path, seed: Path, tmp_path: Path) -> Path:
    git("checkout", "-b", "topic", cwd=seed)
    (seed / "topic.txt").write_text("topic\n", encoding="utf-8")
    git("add", "topic.txt", cwd=seed)
    git("commit", "-m", "topic commit", cwd=seed)
    topic_head = git("rev-parse", "HEAD", cwd=seed)

    git("checkout", "main", cwd=seed)
    (seed / "main.txt").write_text("main\n", encoding="utf-8")
    git("add", "main.txt", cwd=seed)
    git("commit", "-m", "main first parent", cwd=seed)
    git("merge", "--no-ff", "topic", "-m", "merge topic", cwd=seed)
    git("push", "origin", "HEAD:refs/heads/main", cwd=seed)
    git("fetch", "origin", cwd=primary)

    worktree = tmp_path / "merged-worktree"
    git("worktree", "add", "--detach", str(worktree), topic_head, cwd=primary)
    return worktree


def treat_fixture_worktrees_as_idle(monkeypatch: pytest.MonkeyPatch) -> None:
    assess_recent_use = msa_delete.assess_recent_use
    idle_clock_ns = 4_000_000_000_000_000_000

    def assess_at_idle_time(
        manager: msa_delete.DeleteManager, target: str
    ) -> msa_delete.RecentUseAssessment:
        return assess_recent_use(manager, target, now_ns=idle_clock_ns)

    monkeypatch.setattr(msa_delete, "assess_recent_use", assess_at_idle_time)


def isolate_fixture_delete_runtime(
    monkeypatch: pytest.MonkeyPatch, primary: Path
) -> list[list[str]]:
    external_commands: list[list[str]] = []

    def fixture_command_runner(
        argv: list[str], *, cwd: Path | None = None, timeout: int = 30
    ) -> subprocess.CompletedProcess[str]:
        external_commands.append(list(argv))
        if argv[0] == "gh":
            return subprocess.CompletedProcess(argv, 0, "[]\n", "")
        if argv[0] == "crontab":
            return subprocess.CompletedProcess(argv, 0, "", "")
        if Path(argv[0]).name == "lsof":
            return subprocess.CompletedProcess(argv, 1, "", "")
        return subprocess.run(
            argv,
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )

    runtime = msa_delete.Runtime(
        repo=primary,
        protected_file=primary / "tools" / "protected_paths.txt",
        home=primary.parent / "home",
        trash=primary.parent / "Trash",
        log_root=primary.parent / "msa-delete-log",
        main_checkout=primary,
        command_runner=fixture_command_runner,
    )
    monkeypatch.setattr(msa_delete, "default_runtime", lambda: runtime)
    return external_commands


def test_tools_only_update_prints_no_source_risk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, seed = init_repo(tmp_path)
    advance_origin(seed, {"tools/new_helper.py": "helper\n"}, message="tools update")
    git("fetch", "origin", cwd=primary)
    install_process_detector(monkeypatch)
    output = InteractiveStringIO()

    result = run_update(primary, InteractiveStringIO("y\n"), output)

    assert result == 0
    assert "commits=1 changed_files=1" in output.getvalue()
    assert "  src/: 0" in output.getvalue()
    assert "  tools/: 1" in output.getvalue()
    assert SOURCE_UNCHANGED in output.getvalue()


def test_src_update_lists_files_and_warns_about_mixed_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, seed = init_repo(tmp_path)
    advance_origin(
        seed,
        {"src/lottolab/new_module.py": "value = 1\n", "README.md": "updated\n"},
        message="source and root update",
    )
    git("fetch", "origin", cwd=primary)
    install_process_detector(monkeypatch)
    output = InteractiveStringIO()

    result = run_update(primary, InteractiveStringIO("y\n"), output)

    assert result == 0
    assert "commits=1 changed_files=2" in output.getvalue()
    assert "  src/: 1" in output.getvalue()
    assert "  其他: 1" in output.getvalue()
    assert "    src/lottolab/new_module.py" in output.getvalue()
    assert "    README.md" in output.getvalue()
    assert SOURCE_CHANGED in output.getvalue()


def test_no_pending_update_does_not_ask_even_with_blocking_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, _seed = init_repo(tmp_path)
    install_process_detector(monkeypatch)
    head_before = git("rev-parse", "HEAD", cwd=primary)
    output = InteractiveStringIO()

    result = run_update(primary, InteractiveStringIO(), output)

    assert result == 0
    assert "已是最新" in output.getvalue()
    assert "Continue with fast-forward? [y/N]" not in output.getvalue()
    assert "Pending origin/main updates:" not in output.getvalue()
    assert "src/ 未改動" not in output.getvalue()
    assert git("rev-parse", "HEAD", cwd=primary) == head_before


def test_help_shows_confirmation_timeout_default(tmp_path: Path) -> None:
    primary, _seed = init_repo(tmp_path)
    output = InteractiveStringIO()

    result = run_update(primary, InteractiveStringIO(), output, argv=("--help",))

    assert result == 0
    assert "--confirmation-timeout-seconds SECONDS" in output.getvalue()
    assert "default: 600 seconds / 10 minutes" in output.getvalue()


def test_confirmation_timeout_notifies_once_and_preserves_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    primary, seed = init_repo(tmp_path)
    advance_origin(seed, {"tools/change.py": "new helper\n"}, message="tools update")
    install_process_detector(monkeypatch)
    notifications: list[str] = []
    monkeypatch.setattr(msa_update_main, "send_macos_notification", notifications.append)

    def timed_out(_stdin: TextIO, _timeout: int) -> str | None:
        return None

    monkeypatch.setattr(msa_update_main, "_read_confirmation_line", timed_out)
    head_before = git("rev-parse", "HEAD", cwd=primary)
    worktree_before = _worktree_bytes(primary)
    output = InteractiveStringIO()

    result = run_update(
        primary,
        InteractiveStringIO(),
        output,
        argv=("--confirmation-timeout-seconds", "15"),
    )

    assert result == 1
    assert len(notifications) == 1
    assert "最多等待 15 秒" in notifications[0]
    assert "最多等待 15 秒" in output.getvalue()
    assert "逾時拒絕" in output.getvalue()
    assert "timed out after 15 秒" in capsys.readouterr().err
    assert git("rev-parse", "HEAD", cwd=primary) == head_before
    assert _worktree_bytes(primary) == worktree_before


@pytest.mark.parametrize("answer", ("N\n", "\n", ""), ids=("no", "blank", "eof"))
def test_non_yes_answers_refuse_without_changing_checkout(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str
) -> None:
    primary, seed = init_repo(tmp_path)
    advance_origin(seed, {"tools/change.py": "new helper\n"}, message="tools update")
    install_process_detector(monkeypatch)
    head_before = git("rev-parse", "HEAD", cwd=primary)
    worktree_before = _worktree_bytes(primary)

    result = run_update(primary, InteractiveStringIO(answer), InteractiveStringIO())

    assert result == 1
    assert git("rev-parse", "HEAD", cwd=primary) == head_before
    assert _worktree_bytes(primary) == worktree_before


def test_notification_failure_does_not_prevent_explicit_yes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    primary, seed = init_repo(tmp_path)
    advance_origin(seed, {"tools/change.py": "new helper\n"}, message="tools update")
    install_process_detector(monkeypatch)

    def fail_notification(_message: str) -> None:
        raise OSError("synthetic notification failure")

    monkeypatch.setattr(msa_update_main, "send_macos_notification", fail_notification)
    output = InteractiveStringIO()

    result = run_update(primary, InteractiveStringIO("y\n"), output)

    assert result == 0
    assert "Fast-forward complete:" in output.getvalue()
    assert "synthetic notification failure" in capsys.readouterr().err


def test_real_pty_confirmation_timeout_returns_without_mutation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    primary, seed = init_repo(tmp_path)
    advance_origin(
        seed,
        {"tools/blocked_worker.py": "import time\ntime.sleep(61)\n"},
        message="tools update to active blocker",
    )
    blocker = subprocess.Popen(
        [sys.executable, str(primary / "tools" / "blocked_worker.py")],
        cwd=primary,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    blocker_deadline = time.monotonic() + 5
    while time.monotonic() < blocker_deadline:
        process_listing = subprocess.run(
            ["ps", "-p", str(blocker.pid), "-o", "args="],
            cwd=primary,
            capture_output=True,
            text=True,
            check=False,
        )
        if process_listing.returncode == 0 and "blocked_worker.py" in process_listing.stdout:
            break
        time.sleep(0.02)
    else:
        blocker.terminate()
        blocker.wait(timeout=2)
        pytest.fail("the blocker process did not start")
    head_before = git("rev-parse", "HEAD", cwd=primary)
    worktree_before = _worktree_bytes(primary)
    master_fd, slave_fd = pty.openpty()
    command = [
        sys.executable,
        str(primary / "tools" / "msa_update_main.py"),
        "--confirmation-timeout-seconds",
        "1",
    ]
    started = time.monotonic()
    process: subprocess.Popen[bytes] | None = None
    output = bytearray()
    prompt_started: float | None = None
    try:
        assert any(
            item.pid == blocker.pid and item.category == "在用主 checkout 的程式"
            for item in msa_update_main.inspect_processes(primary)
        )
        process = subprocess.Popen(
            command,
            cwd=primary,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
        )
        os.close(slave_fd)
        deadline = started + 20
        while process.poll() is None:
            remaining = deadline - time.monotonic()
            assert remaining > 0, "the PTY command did not return before its safety deadline"
            readable, _, _ = select.select([master_fd], [], [], min(0.2, remaining))
            if readable:
                try:
                    chunk = os.read(master_fd, 8192)
                except OSError:
                    break
                if not chunk:
                    break
                output.extend(chunk)
                if b"Continue with fast-forward? [y/N]" in output and prompt_started is None:
                    prompt_started = time.monotonic()
        while select.select([master_fd], [], [], 0)[0]:
            try:
                chunk = os.read(master_fd, 8192)
            except OSError:
                break
            if not chunk:
                break
            output.extend(chunk)
        exit_code = process.wait(timeout=2)
        elapsed = time.monotonic() - started
        wait_elapsed = time.monotonic() - prompt_started if prompt_started is not None else elapsed
        rendered = output.decode(errors="replace")
        assert exit_code == 1, rendered
        assert prompt_started is not None, rendered
        assert "Continue with fast-forward? [y/N]" in rendered
        assert "最多等待 1 秒" in rendered
        assert "timed out after 1 秒" in rendered
        assert wait_elapsed < 3
        assert git("rev-parse", "HEAD", cwd=primary) == head_before
        assert _worktree_bytes(primary) == worktree_before
        with capsys.disabled():
            print(f"K4_PTY_COMMAND={command!r}")
            print(f"K4_PTY_ELAPSED_SECONDS={elapsed:.3f}")
            print(f"K4_PTY_WAIT_SECONDS={wait_elapsed:.3f}")
            print(f"K4_PTY_EXIT_CODE={exit_code}")
    finally:
        os.close(master_fd)
        if process is not None and process.poll() is None:
            process.kill()
            process.wait(timeout=2)
        blocker.terminate()
        blocker.wait(timeout=2)
        with suppress(OSError):
            os.close(slave_fd)


def test_process_with_non_tty_still_refuses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    primary, seed = init_repo(tmp_path)
    advance_origin(seed, {"tools/change.py": "change\n"}, message="tools update")
    git("fetch", "origin", cwd=primary)
    install_process_detector(monkeypatch)
    output = io.StringIO()

    result = run_update(primary, io.StringIO("y\n"), output)

    captured = capsys.readouterr()
    assert result == 1
    assert "pid=123 type=python" in output.getvalue()
    assert "類別=不明" in output.getvalue()
    assert SOURCE_UNCHANGED in output.getvalue()
    assert "interactive terminal is required" in captured.err


def test_fetch_observes_all_updates_before_single_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, seed = init_repo(tmp_path)
    advance_origin(seed, {"tools/known.py": "known\n"}, message="known update")
    git("fetch", "origin", cwd=primary)
    advance_origin(
        seed,
        {"src/lottolab/fetched.py": "fetched = True\n"},
        message="fetched source update",
    )
    install_process_detector(monkeypatch)
    notifications: list[str] = []
    monkeypatch.setattr(msa_update_main, "send_macos_notification", notifications.append)
    output = InteractiveStringIO()

    result = run_update(primary, InteractiveStringIO("y\n"), output)

    rendered = output.getvalue()
    assert result == 0
    assert rendered.count("Continue with fast-forward? [y/N]") == 1
    assert rendered.count("Pending origin/main updates:") == 1
    assert "commits=2 changed_files=2" in rendered
    assert SOURCE_CHANGED in rendered
    assert "    src/lottolab/fetched.py" in rendered
    assert len(notifications) == 1


def test_reclaim_hint_lists_clean_merged_worktree_and_prints_safe_owner_command(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, seed = init_repo(tmp_path)
    candidate = make_recent_merge(primary, seed, tmp_path)
    isolate_fixture_delete_runtime(monkeypatch, primary)
    treat_fixture_worktrees_as_idle(monkeypatch)
    output = io.StringIO()

    result = run_update(primary, io.StringIO(), output, argv=("--reclaim-hint-only",))

    listing_lines = output.getvalue().splitlines()
    assert result == 0
    assert "Reclaim hint: candidates=1" in listing_lines[0]
    assert f"List: {primary / '.task-data/_scratch/post-merge-reclaim'}" in output.getvalue()
    owner_command = next(line for line in listing_lines if line.startswith("Owner command: "))
    assert str(primary / ".venv/bin/python") in owner_command
    assert str(primary / "tools/msa_delete.py") in owner_command
    assert "--execute --from-list" in owner_command
    assert "--force" not in owner_command

    listing = Path(
        next(line.removeprefix("List: ") for line in listing_lines if line.startswith("List: "))
    )
    assert listing.read_text(encoding="utf-8") == f"{candidate}\n"
    assert "被擋的項目會自動略過" in listing_lines[-1]
    assert "執行期間不要合併 PR" in listing_lines[-1]
    assert "y 要在同一分頁輸入" in listing_lines[-1]


def test_reclaim_hint_filters_unsafe_worktrees_and_includes_mainline_ancestor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, seed = init_repo(tmp_path)
    clean_candidate = make_recent_merge(primary, seed, tmp_path)
    external_commands = isolate_fixture_delete_runtime(monkeypatch, primary)
    treat_fixture_worktrees_as_idle(monkeypatch)
    merged_head = git("rev-parse", "HEAD", cwd=clean_candidate)

    dirty = tmp_path / "dirty-worktree"
    git("worktree", "add", "--detach", str(dirty), merged_head, cwd=primary)
    (dirty / "topic.txt").write_text("dirty\n", encoding="utf-8")

    locked = tmp_path / "locked-worktree"
    git("worktree", "add", "--detach", str(locked), merged_head, cwd=primary)
    git("worktree", "lock", str(locked), cwd=primary)

    protected_root = tmp_path / "protected"
    protected = protected_root / "protected-worktree"
    git("worktree", "add", "--detach", str(protected), merged_head, cwd=primary)
    protected_file = primary / "tools" / "protected_paths.txt"
    protected_file.write_text(f"{protected}\n", encoding="utf-8")

    git("checkout", "-b", "unmerged", cwd=seed)
    (seed / "unmerged.txt").write_text("not merged\n", encoding="utf-8")
    git("add", "unmerged.txt", cwd=seed)
    git("commit", "-m", "unmerged feature", cwd=seed)
    git("push", "origin", "HEAD:refs/heads/unmerged", cwd=seed)
    git("fetch", "origin", cwd=primary)
    unmerged = tmp_path / "unmerged-worktree"
    git(
        "worktree",
        "add",
        "--detach",
        str(unmerged),
        "refs/remotes/origin/unmerged",
        cwd=primary,
    )

    first_parent = git("rev-parse", "refs/remotes/origin/main^1", cwd=primary)
    mainline_ancestor = tmp_path / "mainline-ancestor-worktree"
    git("worktree", "add", "--detach", str(mainline_ancestor), first_parent, cwd=primary)

    output = io.StringIO()
    result = run_update(primary, io.StringIO(), output, argv=("--reclaim-hint-only",))

    assert result == 0
    list_line = next(line for line in output.getvalue().splitlines() if line.startswith("List: "))
    listing = Path(list_line.removeprefix("List: "))
    assert listing.read_text(encoding="utf-8").splitlines() == sorted(
        [str(clean_candidate), str(mainline_ancestor)]
    )
    assert str(primary) not in listing.read_text(encoding="utf-8")
    assert str(dirty) not in listing.read_text(encoding="utf-8")
    assert str(locked) not in listing.read_text(encoding="utf-8")
    assert str(protected) not in listing.read_text(encoding="utf-8")
    assert str(unmerged) not in listing.read_text(encoding="utf-8")
    assert str(mainline_ancestor) in listing.read_text(encoding="utf-8")
    assert external_commands.count(
        ["gh", "pr", "list", "--state", "open", "--json", "headRefName", "--limit", "1000"]
    ) == 1


def test_reclaim_hint_errors_warn_without_changing_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    primary, _seed = init_repo(tmp_path)

    def fail_hint(_main_checkout: Path, _stdout: io.StringIO) -> None:
        raise OSError("synthetic hint failure")

    monkeypatch.setattr(msa_update_main, "_print_reclaim_hint", fail_hint)

    def no_processes(_path: Path) -> list[msa_update_main.ProcessAssessment]:
        return []

    monkeypatch.setattr(msa_update_main, "inspect_processes", no_processes)
    hint_only_result = run_update(
        primary, io.StringIO(), io.StringIO(), argv=("--reclaim-hint-only",)
    )
    normal_output = io.StringIO()
    normal_result = run_update(primary, io.StringIO(), normal_output)

    assert hint_only_result == 0
    assert normal_result == 0
    assert "已是最新" in normal_output.getvalue()
    assert capsys.readouterr().err.count("WARN: reclaim hint failed: synthetic hint failure") == 2


def test_no_reclaim_hint_skips_hint_after_successful_update(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, _seed = init_repo(tmp_path)
    install_process_detector(monkeypatch)
    calls: list[Path] = []

    def record_hint(main_checkout: Path, _stdout: TextIO) -> None:
        calls.append(main_checkout)

    monkeypatch.setattr(
        msa_update_main,
        "_safe_print_reclaim_hint",
        record_hint,
    )

    output = InteractiveStringIO()
    result = run_update(
        primary,
        InteractiveStringIO("y\n"),
        output,
        argv=("--no-reclaim-hint",),
    )

    assert result == 0
    assert "Reclaim hint:" not in output.getvalue()
    assert calls == []


def test_reclaim_hint_only_does_not_fast_forward_or_require_tty(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    primary, seed = init_repo(tmp_path)
    make_recent_merge(primary, seed, tmp_path)
    isolate_fixture_delete_runtime(monkeypatch, primary)
    treat_fixture_worktrees_as_idle(monkeypatch)
    head_before = git("rev-parse", "HEAD", cwd=primary)

    def fail_if_fast_forward_path_is_entered(*_args: object, **_kwargs: object) -> bool:
        raise AssertionError("hint-only must not check or request fast-forward")

    monkeypatch.setattr(
        msa_update_main, "_confirm_idle_processes", fail_if_fast_forward_path_is_entered
    )
    output = io.StringIO()
    result = run_update(primary, io.StringIO(), output, argv=("--reclaim-hint-only",))

    assert result == 0
    assert git("rev-parse", "HEAD", cwd=primary) == head_before
    assert "Reclaim hint: candidates=1" in output.getvalue()


def test_zero_reclaim_candidates_print_one_line_without_creating_directory(
    tmp_path: Path,
) -> None:
    primary, _seed = init_repo(tmp_path)
    output = io.StringIO()

    result = run_update(primary, io.StringIO(), output, argv=("--reclaim-hint-only",))

    assert result == 0
    assert output.getvalue().splitlines() == [
        "Reclaim hint: candidates=0; no clean merged worktrees are eligible."
    ]
    assert not (primary / ".task-data/_scratch/post-merge-reclaim").exists()


def test_recent_merged_candidate_is_blocked_without_owner_command(
    tmp_path: Path,
) -> None:
    primary, seed = init_repo(tmp_path)
    make_recent_merge(primary, seed, tmp_path)
    output = io.StringIO()

    result = run_update(primary, io.StringIO(), output, argv=("--reclaim-hint-only",))

    assert result == 0
    assert "Reclaim hint: candidates=0" in output.getvalue()
    assert "24 小時內使用" in output.getvalue()
    assert "List:" not in output.getvalue()
    assert "Owner command:" not in output.getvalue()


def test_process_classifier_blocks_main_scripts_and_relative_paths(tmp_path: Path) -> None:
    main = tmp_path / "main"
    (main / "tools").mkdir(parents=True)
    script = main / "tools" / "worker.py"
    script.write_text("pass\n", encoding="utf-8")

    absolute = msa_update_main.classify_process(1, "python", f"python {script}", main, tmp_path, "")
    relative = msa_update_main.classify_process(
        2, "python", "python tools/worker.py", main, main, ""
    )

    assert absolute.category == "在用主 checkout 的程式"
    assert str(script) in absolute.reason
    assert relative.category == "在用主 checkout 的程式"
    assert str(script) in relative.files


def test_process_classifier_blocks_main_module_and_pth_fallback(tmp_path: Path) -> None:
    main = tmp_path / "main"
    module = main / "tools" / "worker.py"
    module.parent.mkdir(parents=True)
    module.write_text("pass\n", encoding="utf-8")
    module_use = msa_update_main.classify_process(
        3, "python", "python -m tools.worker", main, tmp_path, str(main)
    )
    assert module_use.category == "在用主 checkout 的程式"
    assert str(module) in module_use.files

    site_packages = main / ".venv/lib/python3.13/site-packages"
    site_packages.mkdir(parents=True)
    (site_packages / "lottolab.pth").write_text(str(main / "src") + "\n", encoding="utf-8")
    source = main / "src/lottolab"
    source.mkdir(parents=True)
    (source / "__init__.py").write_text("pass\n", encoding="utf-8")
    fallback = msa_update_main.classify_process(
        4,
        "python",
        f"{main}/.venv/bin/python -m lottolab",
        main,
        tmp_path,
        "",
    )
    assert fallback.category == "在用主 checkout 的程式"
    assert "lottolab.pth" in fallback.reason


def test_process_classifier_blocks_uvicorn_and_fails_closed_on_missing_inputs(
    tmp_path: Path,
) -> None:
    main = tmp_path / "main"
    main.mkdir()
    service = msa_update_main.classify_process(
        5,
        "uvicorn",
        f"uvicorn --app-dir {main} app:app",
        main,
        tmp_path,
        "",
    )
    no_cwd = msa_update_main.classify_process(6, "python", "python worker.py", main, None, "")
    no_env = msa_update_main.classify_process(7, "python", "python worker.py", main, tmp_path, None)

    assert service.category == "不明"
    assert "uvicorn --app-dir" in service.reason
    assert no_cwd.category == "不明"
    assert "工作目錄" in no_cwd.reason
    assert no_env.category == "不明"
    assert "PYTHONPATH" in no_env.reason


def test_process_classifier_allows_other_worktree_data_args_and_stdlib(tmp_path: Path) -> None:
    main = tmp_path / "main"
    worktree = tmp_path / "worktree"
    (worktree / "tools").mkdir(parents=True)
    script = worktree / "tools" / "worker.py"
    script.write_text("pass\n", encoding="utf-8")
    other_tree = msa_update_main.classify_process(
        8,
        "python",
        f"python {script} {main}/.task-data/input.db",
        main,
        worktree,
        str(worktree / "src"),
    )
    stdlib = msa_update_main.classify_process(
        9,
        "python",
        f"{main}/.venv/bin/python -c 'import json; print(json.dumps({{}}))'",
        main,
        main,
        "",
    )

    assert other_tree.category == "只用到虛擬環境或資料夾路徑"
    assert str(main / ".task-data/input.db") not in other_tree.files
    assert stdlib.category == "只用到虛擬環境或資料夾路徑"


def test_process_classifier_covers_worktree_execution_relationships_and_exclusions(
    tmp_path: Path,
) -> None:
    target = tmp_path / "worktree"
    target.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    script = outside / "worker.py"
    script.write_text("pass\n", encoding="utf-8")
    module = target / "pkg/worker.py"
    module.parent.mkdir(parents=True)
    module.write_text("pass\n", encoding="utf-8")
    prefix_sibling = tmp_path / "worktree-sibling"
    prefix_sibling.mkdir()

    related = [
        msa_update_main.classify_process(
            11,
            "python",
            f"python {script}",
            target,
            target,
            "",
            block_working_directory=True,
        ),
        msa_update_main.classify_process(
            12, "python", f"python {target / 'worker.py'}", target, outside, ""
        ),
        msa_update_main.classify_process(
            13, "python", "python -m pkg.worker", target, outside, str(target)
        ),
        msa_update_main.classify_process(
            14, "python", f"python {script}", target, outside, str(target / "src")
        ),
    ]
    text_argument = msa_update_main.classify_process(
        15,
        "python",
        f"python {script} {target / 'input.db'}",
        target,
        outside,
        "",
    )
    prefix_only = msa_update_main.classify_process(
        16, "python", f"python {script}", target, prefix_sibling, str(prefix_sibling / "src")
    )

    assert all(item.category == "在用主 checkout 的程式" for item in related)
    assert [item.pid for item in related] == [11, 12, 13, 14]
    assert "工作目錄" in related[0].reason
    assert text_argument.category == "只用到虛擬環境或資料夾路徑"
    assert prefix_only.category == "只用到虛擬環境或資料夾路徑"


def test_process_scan_allows_process_that_has_just_exited(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def no_processes(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        del cwd
        own_process = f"{os.getpid()} python\n"
        return subprocess.CompletedProcess(args, 0, own_process, "")

    monkeypatch.setattr(msa_update_main, "_run", no_processes)

    assert msa_update_main.inspect_processes_by_checkout((tmp_path,))[tmp_path.resolve()] == []


def test_process_scan_fails_closed_when_ps_cannot_be_parsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def invalid_listing(args: list[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        del cwd
        return subprocess.CompletedProcess(args, 0, "not a pid listing\n", "")

    monkeypatch.setattr(msa_update_main, "_run", invalid_listing)

    with pytest.raises(OSError, match="current process is missing"):
        msa_update_main.inspect_processes_by_checkout((tmp_path,))


def test_process_files_are_compared_with_pending_update(tmp_path: Path) -> None:
    main = tmp_path / "main"
    tools = main / "tools"
    tools.mkdir(parents=True)
    unchanged = tools / "unchanged.py"
    changed = tools / "changed.py"
    unchanged.write_text("pass\n", encoding="utf-8")
    changed.write_text("pass\n", encoding="utf-8")
    assessments = [
        msa_update_main.ProcessAssessment(
            1, "python", "在用主 checkout 的程式", "known script", (str(unchanged),)
        ),
        msa_update_main.ProcessAssessment(
            2, "python", "在用主 checkout 的程式", "known script", (str(changed),)
        ),
    ]

    compared = msa_update_main.compare_process_files(assessments, main, ["tools/changed.py"])

    assert compared[0].category == "只用到虛擬環境或資料夾路徑"
    assert "tools/unchanged.py" in compared[0].reason
    assert "本次更新未改動" in compared[0].reason
    assert compared[1].category == "在用主 checkout 的程式"
    assert "tools/changed.py" in compared[1].reason


QUEUE_COMMAND = "python -B tools/msa_import_queue.py run --source a.db --source b.db"
MERGE_COMMAND = "python -B tools/msa_merge.py --source a.db --execute"
START = "Tue Dec 29 03:04:00 2020"
LATE_MODULE = "src/lottolab/infrastructure/persistence/project_database_paths.py"
INVENTORY = "src/lottolab/application/native_replay_inventory.py"
PROMPT = "Continue with fast-forward? [y/N]"


def import_repo(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    command: str = QUEUE_COMMAND,
    *,
    workers: int = 0,
) -> tuple[Path, Path]:
    primary, seed = init_repo(
        tmp_path,
        {
            ".gitignore": ".task-data/\n",
            "tools/msa_merge.py": "from lottolab.application import native_replay_inventory\n",
            "tools/msa_main_freshness.py": "",
            "tools/msa_import_queue.py": "",
            "tools/msa_delete.py": "",
            "tools/msa_scratch_clone_guard.py": "",
            "tools/msa_backup_retention.py": (
                "def runtime():\n"
                "    from lottolab.infrastructure.persistence import project_database_paths\n"
            ),
            "config/holdout_boundaries.json": "{}",
            "config/strategy_source_parity.json": "{}",
            INVENTORY: "",
            LATE_MODULE: "",
        },
    )
    commands = {69852: command, **{pid: "python worker.py" for pid in range(10, 10 + workers)}}
    real_run = msa_update_main._run  # pyright: ignore[reportPrivateUsage]

    def run(args: Sequence[str], *, cwd: Path) -> subprocess.CompletedProcess[str]:
        if args[0] == "git":
            return real_run(args, cwd=cwd)
        if args[0] == "lsof":
            lines = [f"p{pid}\nn{primary}" for pid in commands]
        elif args[:2] == ["ps", "eww"]:
            lines = [f"{pid} PYTHONPATH=" for pid in commands]
        elif args[:2] == ["ps", "-axo"]:
            lines = [f"{os.getpid()} python"]
            for pid, cmd in commands.items():
                value = {"pid=,comm=": "python", "pid=,args=": cmd, "pid=,etime=": "04:00"}
                lines.append(f"{pid} {value[args[2]]}")
        else:
            raise AssertionError(args)
        return subprocess.CompletedProcess(args, 0, "\n".join(lines), "")

    monkeypatch.setattr(msa_update_main, "_run", run)

    def started(_pid: int) -> str:
        return START

    def notify(_text: str) -> None:
        pass

    monkeypatch.setattr(msa_update_main, "_process_start_token", started)
    monkeypatch.setattr(msa_update_main, "send_macos_notification", notify)
    return primary, seed


def queue_state(primary: Path, phase: str, *, written: bool = False) -> Path:
    run_id = "a" * 32
    file = primary / ".task-data/_scratch/msa-import-queue/runs" / run_id / "state.json"
    file.parent.mkdir(parents=True, exist_ok=True)
    current = (2 if written else 1) if phase in {"RUNNING", "WAITING_SPACE"} else None
    items = [{"state": "未開始"}, {"state": "未開始"}]
    if written:
        items[0]["state"] = "已寫入，待整批檢查"  # noqa: RUF001
    if current:
        items[current - 1]["state"] = "進行中" if phase == "RUNNING" else "等空間"
    file.write_text(
        json.dumps(
            {
                "run_id": run_id,
                "pid": 69852,
                "pid_start": START,
                "phase": phase,
                "current_item": current,
                "total_items": 2,
                "items": [] if phase == "PREFLIGHT" else items,
            }
        ),
        encoding="utf-8",
    )
    return file


def incident(primary: Path, seed: Path) -> None:
    queue_state(primary, "WAITING_OWNER")
    advance_origin(seed, {INVENTORY: "# changed"}, message="inventory")
    advance_origin(
        seed,
        {
            "src/lottolab/application/strategy_descriptors/__init__.py": "# changed",
            "src/lottolab/application/strategy_descriptors/spr3_source_parity.py": "",
            "src/lottolab/strategies/adapters/biglotto_spr3_source_parity.py": "",
        },
        message="descriptors",
    )
    advance_origin(
        seed,
        {
            "frontend/src/api/__fixtures__/replay-backfill-strategies.json": "[]",
            "tests/integration/test_replay_strategy_inventory_api.py": "",
            "tests/snapshots/replay_strategy_inventory_identities.jsonl": "",
            "tests/unit/test_biglotto_layout_replay.py": "",
            "tests/unit/test_biglotto_spr3_source_parity.py": "",
        },
        message="fixtures",
    )


def test_import_incident(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    primary, seed = import_repo(tmp_path, monkeypatch, workers=11)
    incident(primary, seed)
    output = InteractiveStringIO()
    assert run_update(primary, InteractiveStringIO("y\n"), output) == 1
    rendered = output.getvalue()
    assert rendered.startswith("正式匯入 PID 69852 階段 WAITING_OWNER")
    assert "04:00" in rendered and "已寫入 否" in rendered and "共 2 份" in rendered
    assert rendered.count("先停止匯入再更新") == 1
    assert "可以更新" not in rendered and "等匯入結束" not in rendered
    assert "msa_import_queue.py (PID 69852)" in rendered
    assert INVENTORY in rendered and "pid=69852 type=python" not in rendered
    assert PROMPT not in rendered


@pytest.mark.parametrize("phase", ["PREFLIGHT", "WAITING_OWNER", "WAITING_SPACE", "RUNNING"])
@pytest.mark.parametrize("changed", [True, False])
def test_import_matrix(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, phase: str, changed: bool
) -> None:
    primary, seed = import_repo(tmp_path, monkeypatch)
    file = queue_state(primary, phase)
    original = file.read_bytes()
    before = git("rev-parse", "HEAD", cwd=primary)
    advance_origin(seed, {INVENTORY if changed else "src/unrelated.py": "# new"}, message="new")
    output = InteractiveStringIO()
    rc = run_update(primary, InteractiveStringIO("y\n"), output, ("--no-reclaim-hint",))
    rendered = output.getvalue()
    assert rendered.startswith(f"正式匯入 PID 69852 階段 {phase}")
    if changed:
        assert rc == 1 and PROMPT not in rendered
        assert ("等匯入結束" if phase == "RUNNING" else "先停止匯入再更新") in rendered
        assert git("rev-parse", "HEAD", cwd=primary) == before
    else:
        assert rc == 0 and rendered.count(PROMPT) == 1
        assert "可以更新" in rendered and "不更新" in rendered and "清舊備份" in rendered
        assert git("rev-parse", "HEAD", cwd=primary) == git("rev-parse", "HEAD", cwd=seed)
    assert file.read_bytes() == original


@pytest.mark.parametrize("failure", ["corrupt", "missing", "reuse", "dependencies"])
def test_unverifiable_import_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    primary, seed = import_repo(tmp_path, monkeypatch)
    if failure != "missing":
        file = queue_state(primary, "WAITING_OWNER")
        if failure == "corrupt":
            file.write_text("{", encoding="utf-8")
        if failure == "reuse":

            def reused(_pid: int) -> str:
                return "new"

            monkeypatch.setattr(msa_update_main, "_process_start_token", reused)
        if failure == "dependencies":
            from tools import msa_main_freshness

            def unresolved(_root: str) -> None:
                return None

            monkeypatch.setattr(msa_main_freshness, "merge_dependency_paths", unresolved)
    advance_origin(seed, {"docs/a.md": "ok"}, message="unrelated")
    output = InteractiveStringIO()
    assert run_update(primary, InteractiveStringIO("y\n"), output) == 1
    assert PROMPT not in output.getvalue() and "等匯入結束" in output.getvalue()
    if failure == "reuse":
        assert "正式匯入 PID" not in output.getvalue()


@pytest.mark.parametrize(
    "filename", [LATE_MODULE, "tools/msa_backup_retention.py", "tools/msa_scratch_clone_guard.py"]
)
def test_import_runtime_dependency_after_first_write(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, filename: str
) -> None:
    primary, seed = import_repo(tmp_path, monkeypatch)
    queue_state(primary, "WAITING_SPACE", written=True)
    advance_origin(seed, {filename: "# change"}, message="late")
    output = InteractiveStringIO()
    assert run_update(primary, InteractiveStringIO("y\n"), output) == 1
    rendered = output.getvalue()
    assert "2/2" in rendered and "已寫入 是" in rendered
    assert filename in rendered and "等匯入結束" in rendered and PROMPT not in rendered


@pytest.mark.parametrize("stage", ["預覽中", "等 y", "寫入中", "reuse"])
def test_single_import(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str) -> None:
    primary, seed = import_repo(tmp_path, monkeypatch, MERGE_COMMAND)
    file = primary / ".task-data/_scratch/msa_merge_status/latest.json"
    file.parent.mkdir(parents=True)
    file.write_text(
        json.dumps(
            {
                "pid": 69852,
                "stage": "等 y" if stage == "reuse" else stage,
                "entered_at": "2019-01-01T00:00:00Z"
                if stage == "reuse"
                else "2020-12-29T03:05:00Z",
            }
        ),
        encoding="utf-8",
    )
    advance_origin(seed, {LATE_MODULE: "# change"}, message="late")
    output = InteractiveStringIO()
    assert run_update(primary, InteractiveStringIO("y\n"), output) == 1
    rendered = output.getvalue()
    assert PROMPT not in rendered
    if stage == "reuse":
        assert "正式匯入 PID" not in rendered
    else:
        assert rendered.startswith(f"正式匯入 PID 69852 階段 {stage} 進度 1/1")
        assert ("等匯入結束" if stage == "寫入中" else "先停止匯入再更新") in rendered


@pytest.mark.parametrize("change", ["phase", "main", "both", "corrupt"])
def test_import_recheck(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str) -> None:
    primary, seed = import_repo(tmp_path, monkeypatch)
    file = queue_state(primary, "WAITING_OWNER")
    advance_origin(seed, {"docs/a.md": "ok"}, message="unrelated")
    before = git("rev-parse", "HEAD", cwd=primary)

    class ChangingInput(InteractiveStringIO):
        def readline(self, size: int = -1, /) -> str:
            if self.tell() == 0:
                if change in {"phase", "both"}:
                    queue_state(primary, "RUNNING")
                if change in {"main", "both"}:
                    advance_origin(seed, {LATE_MODULE: "# new"}, message="late")
                if change == "corrupt":
                    file.write_text("{", encoding="utf-8")
            return super().readline(size)

    output = InteractiveStringIO()
    assert run_update(primary, ChangingInput("y\nn\n"), output) == 1
    rendered = output.getvalue()
    assert "可以更新" in rendered
    assert rendered.count(PROMPT) == (2 if change == "phase" else 1)
    if change in {"phase", "both"}:
        assert "RUNNING" in rendered
    if change != "phase":
        assert ("先停止匯入再更新" if change == "main" else "等匯入結束") in rendered
    assert git("rev-parse", "HEAD", cwd=primary) == before


@pytest.mark.parametrize(
    "command",
    [
        "python tools/msa_import_queue.py plan --source a.db",
        "python tools/msa_import_queue.py run --clone-target=test.db",
        "python tools/msa_merge.py --status",
        "python tools/msa_merge.py --execute --clone-target test.db",
        "python worker.py tools/msa_import_queue.py run",
    ],
)
def test_non_import_entrypoints(tmp_path: Path, command: str) -> None:
    identify = msa_update_main._import_tool  # pyright: ignore[reportPrivateUsage]
    assert identify(command, tmp_path, tmp_path) == ""


def test_safe_import_still_requires_owner(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    primary, seed = import_repo(tmp_path, monkeypatch)
    queue_state(primary, "WAITING_OWNER")
    advance_origin(seed, {"docs/a.md": "ok"}, message="unrelated")
    before = git("rev-parse", "HEAD", cwd=primary)
    output = InteractiveStringIO()
    assert run_update(primary, InteractiveStringIO("n\n"), output) == 1
    assert PROMPT in output.getvalue() and "可以更新" in output.getvalue()
    assert git("rev-parse", "HEAD", cwd=primary) == before
