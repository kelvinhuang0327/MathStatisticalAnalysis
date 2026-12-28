"""`msa_update_main.py --remove-merged` against real git repositories and msa_delete."""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import pytest
from tools import msa_delete, msa_update_main

from msa_tool_version_support import stub_official_tool_version

ROOT = Path(__file__).resolve().parents[2]
OLD_SECONDS = 3 * 24 * 60 * 60


def git(*args: str, cwd: Path, env: dict[str, str] | None = None) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=True,
        env={**os.environ, **(env or {})},
    )
    return result.stdout.strip()


class Terminal(io.StringIO):
    def __init__(self, text: str = "", before_answer: Callable[[], None] | None = None) -> None:
        super().__init__(text)
        self.before_answer = before_answer

    def isatty(self) -> bool:
        return True

    def readline(self, size: int = -1, /) -> str:
        if self.before_answer is not None:
            self.before_answer()
        return super().readline(size)


class SilentTerminal(Terminal):
    def __init__(self) -> None:
        super().__init__()
        self.release = threading.Event()

    def readline(self, size: int = -1, /) -> str:
        self.release.wait(5)
        return ""


@dataclass
class Repo:
    primary: Path
    seed: Path
    removable: list[Path]
    kept: dict[str, Path]

    @property
    def worktrees(self) -> list[Path]:
        return [*self.removable, *self.kept.values()]

    def present(self) -> list[Path]:
        return [path for path in self.worktrees if path.exists()]

    def advance_origin(self) -> None:
        (self.seed / "later.txt").write_text("later\n", encoding="utf-8")
        git("add", ".", cwd=self.seed)
        git("commit", "-m", "later", cwd=self.seed)
        git("push", "origin", "HEAD:refs/heads/main", cwd=self.seed)

    def update(self, stdin: io.StringIO, stdout: io.StringIO, *argv: str) -> int:
        return msa_update_main.main(
            argv=argv or ("--remove-merged",),
            script_path=self.primary / "tools/msa_update_main.py",
            stdin=stdin,
            stdout=stdout,
        )


def _age(worktree: Path) -> None:
    old_ns = time.time_ns() - OLD_SECONDS * 1_000_000_000
    for current, directories, filenames in os.walk(worktree):
        directories[:] = [name for name in directories if name != ".git"]
        for filename in filenames:
            if filename != ".git":
                os.utime(Path(current) / filename, ns=(old_ns, old_ns))
    gitdir = Path(git("rev-parse", "--path-format=absolute", "--git-dir", cwd=worktree))
    for relative in ("HEAD", "logs/HEAD", "index"):
        if (gitdir / relative).exists():
            os.utime(gitdir / relative, ns=(old_ns, old_ns))


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Repo:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")

    origin, seed, primary = tmp_path / "origin.git", tmp_path / "seed", tmp_path / "primary"
    git("init", "--bare", "-b", "main", str(origin), cwd=tmp_path)
    git("init", "-b", "main", str(seed), cwd=tmp_path)
    git("config", "user.name", "synthetic", cwd=seed)
    git("config", "user.email", "synthetic@example.invalid", cwd=seed)
    (seed / "tools").mkdir()
    (seed / "src/lottolab").mkdir(parents=True)
    for name in ("msa_update_main.py", "msa_merge_runtime.py"):
        shutil.copyfile(ROOT / "tools" / name, seed / "tools" / name)
    for name in ("tools/msa_delete.py", "tools/msa_scratch_clone_guard.py", "src/lottolab/p.py"):
        (seed / name).write_text("# synthetic\n", encoding="utf-8")
    (seed / "tools/protected_paths.txt").write_text("# none\n", encoding="utf-8")
    (seed / ".gitignore").write_text(".task-data/\n", encoding="utf-8")
    old = {
        "GIT_AUTHOR_DATE": f"@{int(time.time()) - OLD_SECONDS}",
        "GIT_COMMITTER_DATE": f"@{int(time.time()) - OLD_SECONDS}",
    }
    git("add", "-f", ".", cwd=seed)
    git("commit", "-m", "base", cwd=seed, env=old)
    git("remote", "add", "origin", str(origin), cwd=seed)
    git("push", "-u", "origin", "HEAD:refs/heads/main", cwd=seed)
    git("push", "origin", "HEAD:refs/heads/base-only", cwd=seed)

    git("checkout", "-b", "topic", cwd=seed)
    (seed / "topic.txt").write_text("topic\n", encoding="utf-8")
    git("add", "topic.txt", cwd=seed)
    git("commit", "-m", "topic", cwd=seed, env=old)
    topic = git("rev-parse", "HEAD", cwd=seed)
    git("checkout", "main", cwd=seed)
    git("merge", "--no-ff", "topic", "-m", "merge topic", cwd=seed)
    git("push", "origin", "HEAD:refs/heads/main", cwd=seed)
    git("clone", str(origin), str(primary), cwd=tmp_path)

    def add(name: str, *options: str) -> Path:
        path = tmp_path / name
        git("worktree", "add", *(options or ("--detach",)), str(path), topic, cwd=primary)
        return path

    removable = [add(f"clean-{index}") for index in range(3)]
    kept = {
        "dirty": add("dirty"),
        "unpushed": add("unpushed", "-b", "unpushed"),
        "open_pr": add("open-pr", "-b", "open-pr"),
        "recent": add("recent"),
        "locked": add("locked"),
    }
    git("branch", "--set-upstream-to=origin/base-only", "unpushed", cwd=primary)
    git("worktree", "lock", str(kept["locked"]), cwd=primary)
    for path in [*removable, *kept.values()]:
        _age(path)
    (kept["dirty"] / "topic.txt").write_text("changed\n", encoding="utf-8")
    os.utime(kept["recent"] / "topic.txt")

    def external(
        argv: list[str], *, cwd: Path | None = None, timeout: int = 30
    ) -> subprocess.CompletedProcess[str]:
        if argv[0] == "gh":
            return subprocess.CompletedProcess(
                argv, 0, json.dumps([{"headRefName": "open-pr"}]), ""
            )
        if argv[0] == "crontab":
            return subprocess.CompletedProcess(argv, 0, "", "")
        return subprocess.run(
            argv, cwd=cwd, capture_output=True, text=True, check=False, timeout=timeout
        )

    runtime = msa_delete.Runtime(
        repo=primary,
        protected_file=primary / "tools/protected_paths.txt",
        home=home,
        trash=tmp_path / "trash",
        log_root=tmp_path / "log",
        main_checkout=primary,
        command_runner=external,
    )

    def no_freshness_block(*_args: object, **_kwargs: object) -> int:
        return 0

    def no_processes(_main_checkout: Path) -> list[msa_update_main.ProcessAssessment]:
        return []

    monkeypatch.setattr(msa_delete, "default_runtime", lambda: runtime)
    monkeypatch.setattr(msa_delete, "check_main_freshness", no_freshness_block)
    stub_official_tool_version(monkeypatch, msa_delete)
    monkeypatch.setattr(msa_update_main, "inspect_processes", no_processes)
    return Repo(primary, seed, removable, kept)


def test_yes_removes_only_the_three_safe_worktrees(repo: Repo) -> None:
    output = Terminal()

    assert repo.update(Terminal("y\n"), output) == 0

    text = output.getvalue()
    assert repo.present() == list(repo.kept.values()), text
    assert "可移除 3 棵" in text
    assert "獨占空間前 10 大" in text
    assert text.index("可移除 3 棵") < text.index("請輸入一次小寫 y")
    assert "實際移除 3 棵" in text


def test_limit_caps_one_run(repo: Repo) -> None:
    output = Terminal()

    assert repo.update(Terminal("y\n"), output, "--remove-merged", "--remove-limit", "2") == 0

    assert len(repo.present()) == len(repo.worktrees) - 2, output.getvalue()


@pytest.mark.parametrize("answer", ["n\n", "Y\n", "yes\n", ""])
def test_any_other_answer_removes_nothing_after_the_update(repo: Repo, answer: str) -> None:
    repo.advance_origin()
    output = Terminal()

    assert repo.update(Terminal(answer), output) == 0

    assert repo.present() == repo.worktrees
    assert "Fast-forward complete" in output.getvalue()
    assert "實際移除 0 棵" in output.getvalue()


def test_confirmation_timeout_removes_nothing(
    repo: Repo, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo.advance_origin()
    monkeypatch.setattr(msa_delete, "CONFIRMATION_TIMEOUT_SECONDS", 0.1)
    silent = SilentTerminal()
    output = Terminal()
    try:
        assert repo.update(silent, output) == 0
    finally:
        silent.release.set()

    assert repo.present() == repo.worktrees
    assert "Fast-forward complete" in output.getvalue()
    assert "確認逾時" in output.getvalue()


def test_non_interactive_run_behaves_as_without_the_option(repo: Repo) -> None:
    with_option, without_option = io.StringIO(), io.StringIO()

    assert repo.update(io.StringIO("y\n"), with_option, "--remove-merged", "--no-reclaim-hint") == 0
    assert repo.update(io.StringIO("y\n"), without_option, "--no-reclaim-hint") == 0

    assert with_option.getvalue() == without_option.getvalue()
    assert repo.present() == repo.worktrees


def test_worktree_dirtied_before_confirmation_is_skipped(repo: Repo) -> None:
    changed = repo.removable[1]

    def dirty() -> None:
        (changed / "topic.txt").write_text("changed while waiting\n", encoding="utf-8")

    output = Terminal()

    assert repo.update(Terminal("y\n", before_answer=dirty), output) == 0

    assert repo.present() == [changed, *repo.kept.values()], output.getvalue()
    assert "實際移除 2 棵" in output.getvalue()


def test_removal_failure_does_not_change_the_update_result(
    repo: Repo, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(*_args: object, **_kwargs: object) -> None:
        raise OSError("synthetic removal failure")

    monkeypatch.setattr(msa_delete, "default_runtime", fail)
    repo.advance_origin()

    assert repo.update(Terminal("y\n"), Terminal()) == 0

    assert repo.present() == repo.worktrees
    assert "WARN: worktree removal failed: synthetic removal failure" in capsys.readouterr().err


@pytest.mark.parametrize(
    "argv",
    [
        ("--remove-limit", "3"),
        ("--remove-merged", "--remove-limit", "0"),
        ("--remove-merged", "--reclaim-hint-only"),
    ],
)
def test_invalid_option_combinations_are_refused(repo: Repo, argv: tuple[str, ...]) -> None:
    assert repo.update(Terminal("y\n"), Terminal(), *argv) == 2
    assert repo.present() == repo.worktrees
