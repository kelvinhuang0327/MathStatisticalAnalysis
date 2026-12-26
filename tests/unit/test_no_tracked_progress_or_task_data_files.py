"""Ensure the repository does not track task-data or progress markdown files."""

from __future__ import annotations

import os
import shlex
import shutil
import subprocess
import sys
from collections.abc import Iterable
from pathlib import Path, PurePosixPath

REPOSITORY_ROOT = Path(__file__).resolve().parents[2]
PRE_PUSH_SCRIPT = REPOSITORY_ROOT / "tools" / "pre_push_check.sh"


def is_forbidden_tracked_path(path: str) -> bool:
    """Return True when a repo-relative POSIX path must never be tracked by Git."""
    posix = PurePosixPath(path)
    parts = posix.parts
    if parts and parts[0] == ".task-data":
        return True
    name = posix.name
    return name == "progress.md" or name.endswith("-progress.md")


def find_forbidden_tracked_paths(paths: Iterable[str]) -> list[str]:
    """Return sorted repo-relative paths matching the forbidden tracking rules."""
    return sorted({path for path in paths if is_forbidden_tracked_path(path)})


def format_untrack_command(path: str) -> str:
    """Format the git command that untracks path without deleting the local file."""
    quoted = shlex.quote(path)
    if path.startswith("-"):
        return f"git rm --cached -- {quoted}"
    return f"git rm --cached {quoted}"


def format_forbidden_message(forbidden: Iterable[str]) -> str:
    """Build an actionable error message listing every forbidden tracked path."""
    items = sorted(forbidden)
    commands = "\n".join(f"  {format_untrack_command(path)}" for path in items)
    return (
        "Tracked .task-data/ or progress.md files are forbidden in this repository.\n"
        "Remove them from the Git index without deleting local files:\n"
        f"{commands}"
    )


def list_tracked_files(repo_root: Path) -> list[str]:
    """List tracked files in repo_root using NUL-delimited git ls-files."""
    result = subprocess.run(
        [
            "git",
            "-C",
            str(repo_root),
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "ls-files",
            "-z",
        ],
        check=False,
        capture_output=True,
    )
    if result.returncode != 0:
        detail = result.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git ls-files failed ({result.returncode}): {detail}")
    raw = result.stdout.decode("utf-8", errors="surrogateescape")
    return [entry for entry in raw.split("\0") if entry]


def _git(repo_root: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"git {args!r} failed: {result.stderr}"
    return result.stdout


def _init_temp_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "checkout", "-b", "main")
    _git(repo, "config", "user.name", "TPF1 test")
    _git(repo, "config", "user.email", "tpf1@example.invalid")
    _git(repo, "config", "core.excludesFile", "/dev/null")

    tools_dir = repo / "tools"
    tools_dir.mkdir()
    shutil.copy2(PRE_PUSH_SCRIPT, tools_dir / "pre_push_check.sh")
    (repo / ".gitignore").write_text(".task-data/\n", encoding="utf-8")
    (repo / "README.md").write_text("clean\n", encoding="utf-8")
    (repo / "tools" / "msa_progress.py").write_text("VALUE = 1\n", encoding="utf-8")
    frontend_test = repo / "frontend" / "tests" / "pagination-progress.test.ts"
    frontend_test.parent.mkdir(parents=True)
    frontend_test.write_text("export {};\n", encoding="utf-8")

    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", "baseline")
    _git(repo, "update-ref", "refs/remotes/origin/main", "HEAD")
    return repo


def _run_pre_push(repo: Path) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["MSA_VENV_BIN"] = str(Path(sys.executable).parent)
    return subprocess.run(
        [str(repo / "tools" / "pre_push_check.sh")],
        cwd=repo,
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_repository_tracks_no_task_data_or_progress_files() -> None:
    forbidden = find_forbidden_tracked_paths(list_tracked_files(REPOSITORY_ROOT))
    assert not forbidden, format_forbidden_message(forbidden)


def test_rule_flags_only_task_data_and_progress_markdown_files() -> None:
    samples = [
        ".task-data",
        ".task-data/notes.txt",
        ".task-data/_scratch/task/progress.md",
        "progress.md",
        "docs/progress.md",
        ".fwo1-progress.md",
        "rsc6-progress.md",
        "sub/task-progress.md",
        "-progress.md",
        ".task-data-example/file.txt",
        "frontend/tests/best-replay-pagination-progress.test.ts",
        "tests/unit/test_msa_progress.py",
        "tools/msa_progress.py",
        "docs/my_progress.md",
        "README.md",
    ]
    assert find_forbidden_tracked_paths(samples) == [
        "-progress.md",
        ".fwo1-progress.md",
        ".task-data",
        ".task-data/_scratch/task/progress.md",
        ".task-data/notes.txt",
        "docs/progress.md",
        "progress.md",
        "rsc6-progress.md",
        "sub/task-progress.md",
    ]
    assert format_untrack_command("progress.md") == "git rm --cached progress.md"
    assert format_untrack_command("-progress.md") == "git rm --cached -- -progress.md"


def test_temp_repo_allows_normal_and_untracked_ignored_files(tmp_path: Path) -> None:
    repo = _init_temp_repo(tmp_path)
    ignored = repo / ".task-data" / "_scratch" / "local" / "progress.md"
    ignored.parent.mkdir(parents=True)
    ignored.write_text("local only\n", encoding="utf-8")

    assert find_forbidden_tracked_paths(list_tracked_files(repo)) == []
    result = _run_pre_push(repo)
    assert result.returncode == 0, result.stdout + result.stderr


def test_temp_repo_blocks_force_added_task_data_and_progress_files(
    tmp_path: Path,
) -> None:
    repo = _init_temp_repo(tmp_path)
    task_file = repo / ".task-data" / "_scratch" / "demo" / "note.txt"
    task_file.parent.mkdir(parents=True)
    task_file.write_text("scratch\n", encoding="utf-8")
    progress_file = repo / "progress.md"
    progress_file.write_text("task progress\n", encoding="utf-8")
    named_progress = repo / "abc1-progress.md"
    named_progress.write_text("named progress\n", encoding="utf-8")

    _git(
        repo,
        "add",
        "-f",
        ".task-data/_scratch/demo/note.txt",
        "progress.md",
        "abc1-progress.md",
    )
    _git(repo, "commit", "-m", "accidentally track forbidden files")

    forbidden = find_forbidden_tracked_paths(list_tracked_files(repo))
    assert forbidden == [
        ".task-data/_scratch/demo/note.txt",
        "abc1-progress.md",
        "progress.md",
    ]
    message = format_forbidden_message(forbidden)
    for path in forbidden:
        assert f"git rm --cached {path}" in message

    result = _run_pre_push(repo)
    output = result.stdout + result.stderr
    assert result.returncode == 1, output
    assert "push was blocked" in output
    for path in forbidden:
        assert f"git rm --cached {path}" in output
