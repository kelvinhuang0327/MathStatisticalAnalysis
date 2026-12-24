from __future__ import annotations

import argparse
import os
import shutil
import subprocess
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import cast

import pytest
from tools import msa_worktree_new


@pytest.fixture(autouse=True)
def isolate_git_configuration(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", "/dev/null")
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for variable in ("GIT_DIR", "GIT_COMMON_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE"):
        monkeypatch.delenv(variable, raising=False)


def _git(repo: Path, *args: str) -> str:
    env = os.environ.copy()
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        env=env,
        check=True,
        capture_output=True,
        text=True,
    )
    return result.stdout.strip()


def _make_repo(tmp_path: Path) -> tuple[Path, str]:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(tmp_path, "init", "-b", "main", str(repo))
    _git(repo, "config", "user.name", "Test Owner")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "core.filemode", "true")

    (repo / "stable.txt").write_text("stable content\n", encoding="utf-8")
    (repo / "space and\nnewline.txt").write_text("newline path content\n", encoding="utf-8")
    (repo / "version.txt").write_text("base version one\n", encoding="utf-8")
    (repo / "large file 中文.bin").write_bytes(
        b"large base content\n" + b"x" * msa_worktree_new.CLONEFILE_MIN_SIZE_BYTES
    )
    executable = repo / "script.sh"
    executable.write_text("#!/bin/sh\nprintf 'ok\\n'\n", encoding="utf-8")
    executable.chmod(0o755)
    (repo / "alias.txt").symlink_to("stable.txt")
    _git(
        repo,
        "add",
        "--",
        "large file 中文.bin",
        "stable.txt",
        "space and\nnewline.txt",
        "version.txt",
        "script.sh",
        "alias.txt",
    )
    _git(repo, "commit", "-m", "initial")
    base = _git(repo, "rev-parse", "HEAD")

    (repo / "version.txt").write_text("base version two\n", encoding="utf-8")
    (repo / "new-main.txt").write_text("new in main\n", encoding="utf-8")
    _git(repo, "add", "--", "version.txt", "new-main.txt")
    _git(repo, "commit", "-m", "advance main")

    (repo / "version.txt").write_text("uncommitted main edit\n", encoding="utf-8")
    (repo / "local-only.txt").write_text("local file\n", encoding="utf-8")
    return repo, base


def _create(
    repo: Path,
    tmp_path: Path,
    *,
    name: str = "test-worktree",
    base: str,
    branch: str | None = "codex/test-worktree",
    detach: bool = False,
    clone_file: msa_worktree_new.CloneFile | None = None,
    timings: bool = False,
) -> msa_worktree_new.CreationResult:
    return msa_worktree_new.create_worktree(
        repo=repo,
        main_checkout=repo,
        worktree_root=tmp_path / "task-worktrees",
        name=name,
        base=base,
        branch=branch,
        detach=detach,
        clone_file=clone_file,
        timings=timings,
    )


def test_clones_large_path_with_spaces_and_unicode_and_checks_out_other_entries(
    tmp_path: Path,
) -> None:
    repo, base = _make_repo(tmp_path)
    cloned: list[str] = []

    def copy_as_clone(source: Path, destination: Path) -> None:
        cloned.append(source.name)
        shutil.copy2(source, destination)

    result = _create(repo, tmp_path, base=base, clone_file=copy_as_clone)
    target = result.path

    assert result.base_commit == base
    assert result.branch == "codex/test-worktree"
    assert result.cloned_files == 1
    assert result.checked_out_files == 5
    assert result.fallback is False
    assert cloned == ["large file 中文.bin"]
    assert _git(target, "rev-parse", "HEAD") == base
    assert _git(target, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert not any(
        line.startswith("h ") for line in _git(target, "ls-files", "-v").splitlines()
    )
    assert (target / "stable.txt").read_text(encoding="utf-8") == "stable content\n"
    assert (
        (target / "space and\nnewline.txt").read_text(encoding="utf-8")
        == "newline path content\n"
    )
    assert (target / "version.txt").read_text(encoding="utf-8") == "base version one\n"
    assert (target / "large file 中文.bin").read_bytes() == (
        b"large base content\n" + b"x" * msa_worktree_new.CLONEFILE_MIN_SIZE_BYTES
    )
    assert (target / "script.sh").stat().st_mode & 0o111
    assert (target / "alias.txt").is_symlink()
    assert os.readlink(target / "alias.txt") == "stable.txt"
    assert not (target / "local-only.txt").exists()
    assert not (target / "new-main.txt").exists()
    assert (repo / "version.txt").read_text(encoding="utf-8") == "uncommitted main edit\n"
    assert (repo / "local-only.txt").exists()


def test_clone_failure_falls_back_to_git_checkout(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo, base = _make_repo(tmp_path)

    def fail_clone(source: Path, destination: Path) -> None:
        raise OSError(18, "cross-device link", str(destination))

    result = _create(repo, tmp_path, base=base, clone_file=fail_clone)

    assert result.fallback is True
    assert result.cloned_files == 0
    assert result.checked_out_files == 6
    assert _git(result.path, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert "WARN: clonefile failed" in capsys.readouterr().err


def test_git_commands_have_no_fixed_timeout_by_default(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[float | None] = []

    def record_run(
        command: Sequence[str | bytes], **kwargs: object
    ) -> subprocess.CompletedProcess[bytes]:
        timeout = kwargs.get("timeout")
        assert timeout is None or isinstance(timeout, float)
        calls.append(timeout)
        return subprocess.CompletedProcess(command, 0, stdout=b"", stderr=b"")

    monkeypatch.setattr(msa_worktree_new.subprocess, "run", record_run)

    run_git = cast(
        Callable[..., subprocess.CompletedProcess[bytes]],
        vars(msa_worktree_new)["_run_git"],
    )
    result = run_git(tmp_path, ["status"])

    assert result.returncode == 0
    assert calls == [None]


def test_repairs_cloned_target_content_mismatch(tmp_path: Path) -> None:
    repo, base = _make_repo(tmp_path)

    def corrupt_clone(source: Path, destination: Path) -> None:
        shutil.copy2(source, destination)
        if source.name == "large file 中文.bin":
            destination.write_text("corrupted clone\n", encoding="utf-8")

    result = _create(repo, tmp_path, base=base, clone_file=corrupt_clone)

    target = result.path
    assert target.exists()
    assert (target / "large file 中文.bin").read_bytes() == (
        b"large base content\n" + b"x" * msa_worktree_new.CLONEFILE_MIN_SIZE_BYTES
    )
    assert _git(target, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert result.cloned_files == 0
    assert result.full_file_reads == 1


def test_detached_worktree_is_supported(tmp_path: Path) -> None:
    repo, base = _make_repo(tmp_path)

    def copy_as_clone(source: Path, destination: Path) -> None:
        shutil.copy2(source, destination)

    result = _create(
        repo,
        tmp_path,
        name="detached-worktree",
        base=base,
        branch=None,
        detach=True,
        clone_file=copy_as_clone,
    )

    assert result.branch is None
    assert _git(result.path, "rev-parse", "--abbrev-ref", "HEAD") == "HEAD"
    assert _git(result.path, "rev-parse", "HEAD") == base


@pytest.mark.parametrize("name", ["", ".", "..", "nested/name", "nested\\name", "myB649task"])
def test_rejects_invalid_name_before_creating_target(tmp_path: Path, name: str) -> None:
    repo, base = _make_repo(tmp_path)
    root = tmp_path / "task-worktrees"

    with pytest.raises(msa_worktree_new.WorktreeCreationError, match="name must be"):
        _create(repo, tmp_path, name=name, base=base)

    assert not root.exists()


def test_rejects_existing_target_without_touching_it(tmp_path: Path) -> None:
    repo, base = _make_repo(tmp_path)
    root = tmp_path / "task-worktrees"
    target = root / "already-here"
    target.mkdir(parents=True)
    marker = target / "owner-file.txt"
    marker.write_text("keep", encoding="utf-8")

    with pytest.raises(msa_worktree_new.WorktreeCreationError, match="target already exists"):
        _create(repo, tmp_path, name="already-here", base=base)

    assert marker.read_text(encoding="utf-8") == "keep"


def test_rejects_existing_branch(tmp_path: Path) -> None:
    repo, base = _make_repo(tmp_path)
    _git(repo, "branch", "codex/test-worktree")

    with pytest.raises(msa_worktree_new.WorktreeCreationError, match="branch already exists"):
        _create(repo, tmp_path, base=base)


def test_rejects_conflicting_branch_and_detach_options(tmp_path: Path) -> None:
    repo, base = _make_repo(tmp_path)

    with pytest.raises(msa_worktree_new.WorktreeCreationError, match="choose exactly one"):
        _create(repo, tmp_path, base=base, branch="codex/test-worktree", detach=True)


def test_materialization_failure_keeps_residual_and_prints_preview(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, base = _make_repo(tmp_path)

    def fail_checkout(worktree: Path, paths: list[bytes]) -> None:
        raise msa_worktree_new.WorktreeCreationError("simulated checkout failure")

    def copy_as_clone(source: Path, destination: Path) -> None:
        shutil.copy2(source, destination)

    monkeypatch.setattr(msa_worktree_new, "_checkout_paths", fail_checkout)
    with pytest.raises(msa_worktree_new.WorktreeCreationError, match="simulated checkout failure"):
        _create(repo, tmp_path, base=base, clone_file=copy_as_clone)

    target = tmp_path / "task-worktrees/test-worktree"
    assert target.exists()
    output = capsys.readouterr().err
    assert f"RESIDUAL_PATH={target}" in output
    assert "msa_delete preview:" in output


def test_rehashes_source_files_through_git_filters(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(tmp_path, "init", "-b", "main", str(repo))
    _git(repo, "config", "user.name", "Test Owner")
    _git(repo, "config", "user.email", "test@example.invalid")
    _git(repo, "config", "filter.upper.clean", "tr '[:lower:]' '[:upper:]'")
    _git(repo, "config", "filter.upper.smudge", "cat")
    (repo / ".gitattributes").write_text("*.txt filter=upper\n", encoding="utf-8")
    (repo / "filtered.txt").write_bytes(
        b"content\n" + b"x" * msa_worktree_new.CLONEFILE_MIN_SIZE_BYTES
    )
    _git(repo, "add", "--", ".gitattributes", "filtered.txt")
    _git(repo, "commit", "-m", "filtered file")
    base = _git(repo, "rev-parse", "HEAD")

    cloned: list[str] = []

    def copy_as_clone(source: Path, destination: Path) -> None:
        cloned.append(source.name)
        shutil.copy2(source, destination)

    result = _create(repo, tmp_path, name="filtered-worktree", base=base, clone_file=copy_as_clone)

    assert result.cloned_files == 1
    assert cloned == ["filtered.txt"]
    assert (result.path / "filtered.txt").read_bytes() == (
        b"content\n" + b"x" * msa_worktree_new.CLONEFILE_MIN_SIZE_BYTES
    )


def test_repairs_main_checkout_symlink_target_mismatch(tmp_path: Path) -> None:
    repo, base = _make_repo(tmp_path)
    alias = repo / "alias.txt"
    alias.unlink()
    alias.symlink_to("different target")

    result = _create(repo, tmp_path, base=base)

    assert (result.path / "alias.txt").is_symlink()
    assert os.readlink(result.path / "alias.txt") == "stable.txt"
    assert _git(result.path, "status", "--porcelain=v1", "--untracked-files=all") == ""


def test_repairs_source_changed_during_clone(tmp_path: Path) -> None:
    repo, base = _make_repo(tmp_path)

    def mutate_during_copy(source: Path, destination: Path) -> None:
        if source.name != "large file 中文.bin":
            shutil.copy2(source, destination)
            return
        original = source.read_bytes()
        destination.write_bytes(original[:5])
        source.write_bytes(b"faulty content\n")
        with destination.open("ab") as target_file:
            target_file.write(source.read_bytes()[5:])
        shutil.copystat(source, destination)

    result = _create(repo, tmp_path, base=base, clone_file=mutate_during_copy)

    assert (result.path / "large file 中文.bin").read_bytes() == (
        b"large base content\n" + b"x" * msa_worktree_new.CLONEFILE_MIN_SIZE_BYTES
    )
    assert (repo / "large file 中文.bin").read_bytes() == b"faulty content\n"
    assert result.full_file_reads == 0
    assert _git(result.path, "status", "--porcelain=v1", "--untracked-files=all") == ""


def test_detects_content_change_even_when_source_mtime_is_restored(tmp_path: Path) -> None:
    repo, base = _make_repo(tmp_path)
    source = repo / "large file 中文.bin"
    before = source.stat()
    source.write_bytes(b"y" * before.st_size)
    os.utime(source, ns=(before.st_atime_ns, before.st_mtime_ns))

    def copy_as_clone(source_path: Path, destination: Path) -> None:
        shutil.copy2(source_path, destination)

    result = _create(repo, tmp_path, base=base, clone_file=copy_as_clone)

    assert (result.path / "large file 中文.bin").read_bytes() == (
        b"large base content\n" + b"x" * msa_worktree_new.CLONEFILE_MIN_SIZE_BYTES
    )
    assert result.full_file_reads == 1
    assert _git(result.path, "status", "--porcelain=v1", "--untracked-files=all") == ""


@pytest.mark.parametrize("mutation", ["mode", "missing"])
def test_repairs_main_checkout_mode_or_missing_file(
    tmp_path: Path, mutation: str
) -> None:
    repo, base = _make_repo(tmp_path)
    source = repo / "large file 中文.bin"
    expected = source.read_bytes()
    if mutation == "mode":
        source.chmod(0o755)
    else:
        source.unlink()

    result = _create(repo, tmp_path, base=base)
    repaired = result.path / "large file 中文.bin"

    assert repaired.read_bytes() == expected
    assert not (repaired.stat().st_mode & 0o111)
    assert _git(result.path, "status", "--porcelain=v1", "--untracked-files=all") == ""


def test_registers_cloned_files_once_and_first_status_reuses_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(tmp_path, "init", "-b", "main", str(repo))
    _git(repo, "config", "user.name", "Test Owner")
    _git(repo, "config", "user.email", "test@example.invalid")
    clean_filter = tmp_path / "clean-filter.sh"
    clean_filter.write_text(
        "#!/bin/sh\nprintf x >> \"$MSA_FILTER_LOG\"\nexec cat\n",
        encoding="utf-8",
    )
    _git(repo, "config", "filter.count.clean", f"sh {clean_filter}")
    info_attributes = repo / ".git/info/attributes"
    info_attributes.parent.mkdir(parents=True, exist_ok=True)
    info_attributes.write_text("*.data filter=count\n", encoding="utf-8")
    (repo / "one.data").write_bytes(
        b"first content\n" + b"x" * msa_worktree_new.CLONEFILE_MIN_SIZE_BYTES
    )
    (repo / "two.data").write_bytes(
        b"second content\n" + b"y" * msa_worktree_new.CLONEFILE_MIN_SIZE_BYTES
    )
    old_mtime_ns = 1_600_000_000_000_000_000
    for source in (repo / "one.data", repo / "two.data"):
        os.utime(source, ns=(old_mtime_ns, old_mtime_ns))
    _git(repo, "add", "--", "one.data", "two.data")
    _git(repo, "commit", "-m", "filtered content")
    base = _git(repo, "rev-parse", "HEAD")
    filter_log = tmp_path / "filter.log"
    filter_log.write_bytes(b"")
    monkeypatch.setenv("MSA_FILTER_LOG", str(filter_log))
    update_index_calls: list[Sequence[str | bytes]] = []
    original_run_git = cast(
        Callable[..., subprocess.CompletedProcess[bytes]],
        vars(msa_worktree_new)["_run_git"],
    )

    def record_update_index(
        cwd: Path,
        args: Sequence[str | bytes],
        *,
        input_bytes: bytes | None = None,
        check: bool = True,
        timeout: float = 180,
    ) -> subprocess.CompletedProcess[bytes]:
        if list(args) == ["update-index", "-z", "--stdin"]:
            update_index_calls.append(args)
        return original_run_git(
            cwd,
            args,
            input_bytes=input_bytes,
            check=check,
            timeout=timeout,
        )

    def copy_file(source: Path, destination: Path) -> None:
        shutil.copy2(source, destination)

    monkeypatch.setattr(msa_worktree_new, "_run_git", record_update_index)
    result = _create(
        repo,
        tmp_path,
        name="filtered-worktree",
        base=base,
        clone_file=copy_file,
    )

    assert result.full_file_reads == 2
    assert len(update_index_calls) == 1
    assert filter_log.read_bytes() == b"xx"
    assert _git(result.path, "status", "--porcelain=v1", "--untracked-files=all") == ""
    assert filter_log.read_bytes() == b"xx"


def test_reports_optional_phase_timings(tmp_path: Path) -> None:
    repo, base = _make_repo(tmp_path)

    def copy_file(source: Path, destination: Path) -> None:
        shutil.copy2(source, destination)

    result = _create(repo, tmp_path, base=base, clone_file=copy_file, timings=True)

    assert [name for name, _ in result.phase_timings] == [
        "branch_query",
        "index",
        "clone",
        "supplement",
        "verification",
        "final_status",
    ]
    assert result.full_file_reads == 1
    assert all(seconds >= 0 for _, seconds in result.phase_timings)


def test_parses_nul_delimited_diff_index_paths() -> None:
    paths = msa_worktree_new.parse_nul_paths(
        "space and\nnewline.txt\0colon: name\0中文 檔案\0".encode()
    )

    assert paths == [b"space and\nnewline.txt", b"colon: name", "中文 檔案".encode()]


def test_cli_parser_accepts_branch_or_detach() -> None:
    parser = msa_worktree_new.build_parser()

    branch_args: argparse.Namespace = parser.parse_args(
        ["new-name", "--branch", "codex/new-name"]
    )
    detach_args: argparse.Namespace = parser.parse_args(
        ["new-name", "--detach", "--base", "abc123"]
    )
    timed_args: argparse.Namespace = parser.parse_args(
        ["timed-name", "--branch", "codex/timed-name", "--timings"]
    )

    assert branch_args.name == "new-name"
    assert branch_args.branch == "codex/new-name"
    assert detach_args.detach is True
    assert detach_args.base == "abc123"
    assert timed_args.timings is True


@pytest.mark.parametrize("run_from_linked_worktree", [False, True])
def test_cli_uses_the_same_root_beside_the_main_checkout(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    run_from_linked_worktree: bool,
) -> None:
    repo, base = _make_repo(tmp_path)
    linked = tmp_path / "elsewhere" / "linked"
    _git(repo, "worktree", "add", "--detach", str(linked), base)
    checkout = linked if run_from_linked_worktree else repo
    monkeypatch.setattr(msa_worktree_new, "CANONICAL_REPO", repo.resolve())
    monkeypatch.setattr(
        msa_worktree_new, "__file__", str(checkout / "tools" / "msa_worktree_new.py")
    )

    assert msa_worktree_new.main(["from-cli", "--detach", "--base", base]) == 0

    created = repo.resolve().parent / ".task-worktrees" / "from-cli"
    assert _git(created, "rev-parse", "HEAD") == base
