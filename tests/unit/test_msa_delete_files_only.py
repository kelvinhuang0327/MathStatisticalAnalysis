from __future__ import annotations

import io
import os
import subprocess
import sys
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, cast

import pytest
from tools import msa_delete

# Traditional Chinese output assertions intentionally use full-width punctuation.
# ruff: noqa: RUF001


def _calls() -> list[list[str]]:
    return []


def _paths() -> set[Path]:
    return set()


def _worktree_roots() -> list[Path]:
    return []


def _real_conversation_path_prefixes() -> tuple[str, str]:
    # These comparison-only strings are never resolved, opened, or statted.
    user_root = "/" + "Users/" + "kelvin"
    return user_root + "/.codex", user_root + "/.claude"


def _unexpected_capture_guard(
    runtime: msa_delete.Runtime,
) -> msa_delete.ExecutionGuardSnapshot:
    del runtime
    raise AssertionError("files-only preview must not hash execution guard files")


def _freshness(
    tool_name: str,
    args: Sequence[str] | None = None,
    *,
    repo_path: Path | None = None,
    stdout: io.TextIOBase | None = None,
    stderr: io.TextIOBase | None = None,
) -> int:
    del tool_name, args, repo_path, stdout, stderr
    return 0


@dataclass
class Context:
    repo: Path
    scratch: Path
    home: Path
    trash: Path
    log_root: Path
    protected_file: Path
    protected_targets: set[Path] = field(default_factory=_paths)
    worktree_roots: list[Path] = field(default_factory=_worktree_roots)
    command_calls: list[list[str]] = field(default_factory=_calls)

    def runtime(self) -> msa_delete.Runtime:
        return msa_delete.Runtime(
            repo=self.repo,
            protected_file=self.protected_file,
            home=self.home,
            trash=self.trash,
            log_root=self.log_root,
            main_checkout=self.repo,
            command_runner=self.run,
        )

    def run(
        self,
        argv: list[str],
        *,
        cwd: Path | None = None,
        timeout: int = 30,
    ) -> subprocess.CompletedProcess[str]:
        del cwd, timeout
        self.command_calls.append(list(argv))
        if "worktree" in argv and "list" in argv:
            worktree_output = "\n\n".join(
                f"worktree {path}" for path in self.worktree_roots
            )
            return subprocess.CompletedProcess(
                argv, 0, f"{worktree_output}\n" if worktree_output else "", ""
            )
        return subprocess.CompletedProcess(argv, 0, "", "")


def _context(tmp_path: Path) -> Context:
    root = tmp_path.resolve()
    repo = root / "repo"
    repo.mkdir()
    scratch = repo / ".task-data/_scratch/cx2-test"
    scratch.mkdir(parents=True)
    (repo / "tools").mkdir()
    (repo / "tools/msa_delete.py").write_text("# synthetic tool\n", encoding="utf-8")
    protected_file = repo / "tools/protected_paths.txt"
    protected_file.write_text("# synthetic protections\n", encoding="utf-8")
    home = root / "home"
    home.mkdir()
    return Context(
        repo=repo,
        scratch=scratch,
        home=home,
        trash=root / "trash",
        log_root=scratch / "msa_delete_log",
        protected_file=protected_file,
        worktree_roots=[repo],
    )


def _install_synthetic_protections(
    monkeypatch: pytest.MonkeyPatch, context: Context
) -> None:
    def collect(
        manager: msa_delete.DeleteManager, target: Path | None = None
    ) -> msa_delete.ProtectionSnapshot:
        del manager, target
        return msa_delete.ProtectionSnapshot(
            paths=[
                msa_delete.ProtectedPath(path, "synthetic fixture")
                for path in sorted(context.protected_targets, key=str)
            ]
        )

    monkeypatch.setattr(msa_delete.DeleteManager, "_collect_protections", collect)
    def fake_private_size(path: Path) -> msa_delete.PrivateSize:
        return msa_delete.PrivateSize({(0, hash(path)): 1})

    monkeypatch.setattr(msa_delete, "measure_private_size", fake_private_size)


class TrackedOutput(io.StringIO):
    def __init__(self, decision_count: list[int]):
        super().__init__()
        self.decision_count = decision_count
        self.flush_counts: list[int] = []

    def flush(self) -> None:
        self.flush_counts.append(self.decision_count[0])
        super().flush()


def _recording_manager(
    monkeypatch: pytest.MonkeyPatch,
    records: list[msa_delete.Decision],
) -> None:
    original = msa_delete.DeleteManager.record

    def record(
        manager: msa_delete.DeleteManager,
        decision: msa_delete.Decision,
        result: str,
        *,
        extra: dict[str, str] | None = None,
    ) -> int:
        status = original(manager, decision, result, extra=extra)
        records.append(decision)
        return status

    monkeypatch.setattr(msa_delete.DeleteManager, "record", record)


def _monitor_reads(
    monkeypatch: pytest.MonkeyPatch,
    protected_roots: tuple[Path, ...],
    forbidden_path_prefixes: tuple[str, ...] = (),
) -> tuple[list[str], list[Path], list[list[str]]]:
    opened: list[str] = []
    walked: list[Path] = []
    subprocess_paths: list[list[str]] = []
    normalized_roots = tuple(os.path.normpath(os.fspath(root)) for root in protected_roots)
    normalized_forbidden = tuple(
        os.path.normpath(prefix) for prefix in forbidden_path_prefixes
    )

    def is_protected_path(candidate: str) -> bool:
        normalized = os.path.normpath(candidate)
        return any(
            normalized == root or normalized.startswith(root + os.sep)
            for root in (*normalized_roots, *normalized_forbidden)
        )

    def audit(event: str, args: tuple[object, ...]) -> None:
        if event != "open" or not args:
            return
        candidate = args[0]
        if not isinstance(candidate, (str, bytes, os.PathLike)):
            return
        try:
            path = os.path.normpath(os.fsdecode(os.fspath(candidate)))
        except (TypeError, OSError):
            return
        if is_protected_path(path):
            opened.append(path)
            raise PermissionError("test monitor blocked a protected file open")

    sys.addaudithook(audit)
    original_walk = os.walk

    def watch_walk(
        top: str | os.PathLike[str], *args: Any, **kwargs: Any
    ) -> Iterator[tuple[str, list[str], list[str]]]:
        candidate = os.path.normpath(str(top))
        if is_protected_path(candidate):
            walked.append(Path(candidate))
            return iter(())
        return original_walk(top, *args, **kwargs)

    monkeypatch.setattr(msa_delete.os, "walk", watch_walk)
    original_scandir = os.scandir

    def watch_scandir(path: str | os.PathLike[str]):
        candidate = os.path.normpath(str(path))
        if is_protected_path(candidate):
            walked.append(Path(candidate))
            raise PermissionError("test monitor blocked a protected directory scan")
        return original_scandir(path)

    monkeypatch.setattr(msa_delete.os, "scandir", watch_scandir)
    original_subprocess_run = cast(
        Any, subprocess.run
    )

    def watch_subprocess_run(
        *args: Any, **kwargs: Any
    ) -> subprocess.CompletedProcess[str]:
        command: object = args[0] if args else kwargs.get("args", [])
        if isinstance(command, (list, tuple)):
            command_items = cast(list[object] | tuple[object, ...], command)
            command_paths: list[str] = []
            for part in command_items:
                if isinstance(part, str):
                    command_paths.append(part)
            if any(is_protected_path(part) for part in command_paths):
                subprocess_paths.append(command_paths)
                return subprocess.CompletedProcess(
                    command_paths, 1, "", "test monitor blocked protected command path"
                )
        return original_subprocess_run(*args, **kwargs)

    monkeypatch.setattr(msa_delete.subprocess, "run", watch_subprocess_run)
    original_run = msa_delete.DeleteManager._run  # pyright: ignore[reportPrivateUsage]

    def watch_run(
        manager: msa_delete.DeleteManager,
        argv: list[str],
        *,
        cwd: Path | None = None,
    ) -> subprocess.CompletedProcess[str]:
        flattened = [str(part) for part in argv]
        if any(is_protected_path(part) for part in flattened if part.startswith("/")):
            subprocess_paths.append(flattened)
            return subprocess.CompletedProcess(
                argv, 1, "", "test monitor blocked protected command path"
            )
        return original_run(manager, argv, cwd=cwd)

    monkeypatch.setattr(msa_delete.DeleteManager, "_run", watch_run)
    return opened, walked, subprocess_paths


def _list_file(context: Context, *targets: Path) -> Path:
    path = context.scratch / "targets.txt"
    path.write_text("".join(f"{target}\n" for target in targets), encoding="utf-8")
    return path


def _run_files_only(
    context: Context,
    list_path: Path,
    *,
    stdout: io.StringIO | None = None,
) -> tuple[int, io.StringIO]:
    output = stdout or io.StringIO()
    result = msa_delete._run_batch(  # pyright: ignore[reportPrivateUsage]
        list_path,
        execute=False,
        files_only_preview=True,
        runtime=context.runtime(),
        execution_guard=msa_delete.ExecutionGuardSnapshot(None, None, None),
        stdin=io.StringIO(),
        stdout=output,
    )
    return result, output


def test_files_only_preflight_and_batch_share_protection_scan(tmp_path: Path) -> None:
    context = _context(tmp_path)
    target_root = tmp_path / "targets"
    target_root.mkdir()
    targets = [target_root / "one", target_root / "two"]
    for target in targets:
        target.write_text("synthetic", encoding="utf-8")
    list_path = _list_file(context, *targets)

    code, output = _run_files_only(context, list_path)

    assert code == 0
    assert "總數 2，允許 2，擋下 0" in output.getvalue()
    assert sum("grep" in call for call in context.command_calls) == 2
    assert sum(
        "worktree" in call and "list" in call for call in context.command_calls
    ) == 1


def test_121_synthetic_files_preview_has_zero_content_reads_and_flushes_each_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    targets_root = tmp_path.resolve() / "synthetic-targets"
    targets_root.mkdir()
    targets: list[Path] = []
    for index in range(121):
        target = targets_root / f"session-{index:03}.jsonl"
        target.write_text(f"synthetic private content {index}\n", encoding="utf-8")
        targets.append(target)
    context.protected_targets.add(targets[17])
    list_path = _list_file(context, *targets)
    _install_synthetic_protections(monkeypatch, context)

    records: list[msa_delete.Decision] = []
    opened, walked, subprocess_paths = _monitor_reads(
        monkeypatch,
        (targets_root, context.home / ".codex", context.home / ".claude"),
        _real_conversation_path_prefixes(),
    )
    output = TrackedOutput([0])
    _recording_manager_with_count(monkeypatch, records, output)

    code, rendered = _run_files_only(context, list_path, stdout=output)

    assert code == 0
    assert len(records) == 121
    assert len({decision.target for decision in records}) == 121
    assert sum(decision.allowed for decision in records) == 120
    assert sum(not decision.allowed for decision in records) == 1
    assert not opened
    assert not walked
    assert not subprocess_paths
    assert len(context.command_calls) == 1
    assert "worktree" in context.command_calls[0]
    assert "status" not in context.command_calls[0]
    assert all(str(targets_root) not in arg for arg in context.command_calls[0])
    assert all(count >= 1 for count in output.flush_counts[:121])
    assert output.flush_counts[:121] == list(range(1, 122))
    assert "總數 121，允許 120，擋下 1" in rendered.getvalue()


def _recording_manager_with_count(
    monkeypatch: pytest.MonkeyPatch,
    records: list[msa_delete.Decision],
    output: TrackedOutput,
) -> None:
    original = msa_delete.DeleteManager.record

    def record(
        manager: msa_delete.DeleteManager,
        decision: msa_delete.Decision,
        result: str,
        *,
        extra: dict[str, str] | None = None,
    ) -> int:
        status = original(manager, decision, result, extra=extra)
        records.append(decision)
        output.decision_count[0] = len(records)
        return status

    monkeypatch.setattr(msa_delete.DeleteManager, "record", record)


@pytest.mark.parametrize("kind", ["directory", "symlink", "hardlink", "empty"])
def test_files_only_list_rejects_invalid_or_ambiguous_entries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    context = _context(tmp_path)
    _install_synthetic_protections(monkeypatch, context)
    target = tmp_path.resolve() / "target.txt"
    target.write_text("synthetic content\n", encoding="utf-8")
    list_path = context.scratch / "bad-list.txt"
    if kind == "directory":
        list_path.mkdir()
    elif kind == "symlink":
        external = tmp_path.resolve() / "outside-list.txt"
        external.write_text(f"{target}\n", encoding="utf-8")
        list_path.symlink_to(external)
    elif kind == "hardlink":
        original = context.scratch / "original-list.txt"
        original.write_text(f"{target}\n", encoding="utf-8")
        os.link(original, list_path)
    else:
        list_path.write_text("# no entries\n\n", encoding="utf-8")

    with pytest.raises((OSError, ValueError)):
        msa_delete._read_files_only_target_list(  # pyright: ignore[reportPrivateUsage]
            list_path, context.runtime()
        )


def test_files_only_list_must_be_under_project_scratch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    _install_synthetic_protections(monkeypatch, context)
    target = tmp_path.resolve() / "target.txt"
    target.write_text("synthetic\n", encoding="utf-8")
    outside = tmp_path.resolve() / "outside.txt"
    outside.write_text(f"{target}\n", encoding="utf-8")

    with pytest.raises(ValueError, match="_scratch"):
        msa_delete._read_files_only_target_list(  # pyright: ignore[reportPrivateUsage]
            outside, context.runtime()
        )


def test_files_only_rejects_restricted_list_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    list_path = context.scratch / "restricted-list.txt"
    target = tmp_path.resolve() / "target.txt"
    target.write_text("synthetic\n", encoding="utf-8")
    list_path.write_text(f"{target}\n", encoding="utf-8")
    context.protected_targets.add(list_path)
    _install_synthetic_protections(monkeypatch, context)

    with pytest.raises(ValueError, match="清單路徑受保護"):
        msa_delete._read_files_only_target_list(  # pyright: ignore[reportPrivateUsage]
            list_path, context.runtime()
        )


def test_files_only_rejects_mixed_target_types_before_any_decision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    _install_synthetic_protections(monkeypatch, context)
    ordinary = tmp_path.resolve() / "ordinary.txt"
    ordinary.write_text("synthetic\n", encoding="utf-8")
    directory = tmp_path.resolve() / "directory"
    directory.mkdir()
    list_path = _list_file(context, ordinary, directory)
    opened, walked, _ = _monitor_reads(
        monkeypatch, (ordinary, directory, context.home / ".codex", context.home / ".claude")
    )
    records: list[msa_delete.Decision] = []
    _recording_manager(monkeypatch, records)

    with pytest.raises(ValueError, match="一般檔案"):
        _run_files_only(context, list_path)

    assert not records
    assert not opened
    assert not walked


def test_files_only_rejects_target_symlink_and_noncanonical_alias(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    _install_synthetic_protections(monkeypatch, context)
    target = tmp_path.resolve() / "target.txt"
    target.write_text("synthetic\n", encoding="utf-8")
    alias = tmp_path.resolve() / "target-alias.txt"
    alias.symlink_to(target)
    list_path = _list_file(context, alias)

    with pytest.raises(ValueError, match="符號連結"):
        msa_delete._read_files_only_target_list(  # pyright: ignore[reportPrivateUsage]
            list_path, context.runtime()
        )

    list_path.write_text(f"{target.parent}/./{target.name}\n", encoding="utf-8")
    with pytest.raises(ValueError, match="非法路徑元件"):
        msa_delete._read_files_only_target_list(  # pyright: ignore[reportPrivateUsage]
            list_path, context.runtime()
        )


def test_files_only_rechecks_target_type_after_initial_preflight(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    _install_synthetic_protections(monkeypatch, context)
    target = tmp_path.resolve() / "changes-type.txt"
    target.write_text("synthetic\n", encoding="utf-8")
    list_path = _list_file(context, target)
    original = msa_delete._merge_pending_guard  # pyright: ignore[reportPrivateUsage]
    replaced = False

    def replace_during_check(
        candidate: Path,
        scratch_root: Path,
        audit_path: Path,
        *,
        runtime: msa_delete.Runtime | None = None,
        files_only_preview: bool = False,
    ) -> tuple[str | None, str | None]:
        nonlocal replaced
        if files_only_preview and candidate == target and not replaced:
            target.unlink()
            target.mkdir()
            replaced = True
        return original(
            candidate,
            scratch_root,
            audit_path,
            runtime=runtime,
            files_only_preview=files_only_preview,
        )

    monkeypatch.setattr(msa_delete, "_merge_pending_guard", replace_during_check)
    code, output = _run_files_only(context, list_path)

    assert code == 0
    assert replaced
    assert "擋下" in output.getvalue()
    assert "型態" in output.getvalue() or "一般檔案" in output.getvalue()
    assert target.is_dir()


def test_files_only_rejects_list_type_change_during_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    _install_synthetic_protections(monkeypatch, context)
    target = tmp_path.resolve() / "target.txt"
    target.write_text("synthetic\n", encoding="utf-8")
    list_path = _list_file(context, target)
    original_read = os.read
    changed = False

    def change_after_read(fd: int, size: int) -> bytes:
        nonlocal changed
        contents = original_read(fd, size)
        if contents and not changed:
            list_path.unlink()
            list_path.mkdir()
            changed = True
        return contents

    monkeypatch.setattr(msa_delete.os, "read", change_after_read)
    with pytest.raises(ValueError, match="型態或中繼資料改變"):
        msa_delete._read_files_only_target_list(  # pyright: ignore[reportPrivateUsage]
            list_path, context.runtime()
        )


def test_files_only_cli_rejects_execute_and_missing_list_before_preview(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    monkeypatch.setattr(
        msa_delete, "_capture_execution_guard", _unexpected_capture_guard
    )
    monkeypatch.setattr(msa_delete, "check_main_freshness", _freshness)
    target = tmp_path.resolve() / "target.txt"
    target.write_text("synthetic\n", encoding="utf-8")
    list_path = _list_file(context, target)
    opened, walked, _ = _monitor_reads(
        monkeypatch, (target.parent, context.home / ".codex", context.home / ".claude")
    )

    with pytest.raises(SystemExit) as execute_error:
        msa_delete._main(  # pyright: ignore[reportPrivateUsage]
            ["--files-only-preview", "--execute", "--from-list", str(list_path)],
            runtime=context.runtime(),
            stdout=io.StringIO(),
        )
    with pytest.raises(SystemExit) as missing_error:
        msa_delete._main(  # pyright: ignore[reportPrivateUsage]
            ["--files-only-preview"], runtime=context.runtime(), stdout=io.StringIO()
        )

    assert execute_error.value.code == 2
    assert missing_error.value.code == 2
    assert not opened
    assert not walked


def test_protected_target_is_blocked_in_files_only_mode(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    target = tmp_path.resolve() / "protected.txt"
    target.write_text("synthetic protected file\n", encoding="utf-8")
    context.protected_targets.add(target)
    _install_synthetic_protections(monkeypatch, context)
    list_path = _list_file(context, target)

    code, output = _run_files_only(context, list_path)

    assert code == 0
    assert "擋下" in output.getvalue()
    assert "synthetic fixture" in output.getvalue()


@pytest.mark.parametrize("source_dir", ["tools", "src/lottolab"])
def test_files_only_rejects_protection_source_target_without_opening_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    source_dir: str,
) -> None:
    context = _context(tmp_path)
    target_root = context.repo / source_dir
    target_root.mkdir(parents=True, exist_ok=True)
    target = target_root / "candidate.txt"
    target.write_text("synthetic source content\n", encoding="utf-8")
    list_path = _list_file(context, target)
    _install_synthetic_protections(monkeypatch, context)
    opened, walked, subprocess_paths = _monitor_reads(
        monkeypatch,
        (target, context.home / ".codex", context.home / ".claude"),
        _real_conversation_path_prefixes(),
    )
    monkeypatch.setattr(
        msa_delete, "_capture_execution_guard", _unexpected_capture_guard
    )
    monkeypatch.setattr(msa_delete, "check_main_freshness", _freshness)
    output = io.StringIO()

    code = msa_delete._main(  # pyright: ignore[reportPrivateUsage]
        ["--files-only-preview", "--from-list", str(list_path)],
        runtime=context.runtime(),
        stdout=output,
    )

    assert code == 2
    assert "讀取範圍" in output.getvalue()
    assert not opened
    assert not walked
    assert not subprocess_paths
    assert context.command_calls == []


def test_files_only_rejects_nested_worktree_target_without_git_status(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    worktree_root = tmp_path.resolve() / "linked-worktree"
    worktree_root.mkdir()
    context.worktree_roots.append(worktree_root)
    target = worktree_root / "uncommitted.txt"
    target.write_text("synthetic worktree content\n", encoding="utf-8")
    list_path = _list_file(context, target)
    _install_synthetic_protections(monkeypatch, context)
    opened, walked, subprocess_paths = _monitor_reads(
        monkeypatch,
        (worktree_root, context.home / ".codex", context.home / ".claude"),
        _real_conversation_path_prefixes(),
    )

    code, output = _run_files_only(context, list_path)

    assert code == 0
    assert "擋下" in output.getvalue()
    assert "Git worktree" in output.getvalue()
    assert not opened
    assert not walked
    assert not subprocess_paths
    assert len(context.command_calls) == 1
    assert "worktree" in context.command_calls[0]
    assert "list" in context.command_calls[0]
    assert "status" not in context.command_calls[0]
    assert str(target) not in context.command_calls[0]


def test_files_only_blocks_merge_pending_ancestor_without_directory_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    pending_dir = context.scratch / "pending-container"
    pending_dir.mkdir()
    (pending_dir / msa_delete._MERGE_PENDING_NAME).write_text(  # pyright: ignore[reportPrivateUsage]
        "synthetic marker content\n", encoding="utf-8"
    )
    target = pending_dir / "candidate.txt"
    target.write_text("synthetic candidate content\n", encoding="utf-8")
    list_path = _list_file(context, target)
    _install_synthetic_protections(monkeypatch, context)
    opened, walked, subprocess_paths = _monitor_reads(
        monkeypatch,
        (target, context.home / ".codex", context.home / ".claude"),
        _real_conversation_path_prefixes(),
    )

    code, output = _run_files_only(context, list_path)

    assert code == 0
    assert "待合併暫存庫" in output.getvalue()
    assert not opened
    assert not walked
    assert not subprocess_paths


def test_files_only_rejects_external_database_map_target_before_map_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    database_root = context.repo / "data/databases"
    database_root.mkdir(parents=True)
    target_map = tmp_path.resolve() / "external-source-map.json"
    target_map.write_text('{"synthetic":"target content"}\n', encoding="utf-8")
    locations = database_root / "database-locations.json"
    locations.write_text(
        f'{{"source_to_target_map":"{target_map}"}}\n', encoding="utf-8"
    )
    list_path = _list_file(context, target_map)
    _install_synthetic_protections(monkeypatch, context)
    opened, walked, subprocess_paths = _monitor_reads(
        monkeypatch,
        (target_map, context.home / ".codex", context.home / ".claude"),
        _real_conversation_path_prefixes(),
    )

    with pytest.raises(ValueError, match="映射檔讀取"):
        msa_delete._read_files_only_target_list(  # pyright: ignore[reportPrivateUsage]
            list_path, context.runtime()
        )

    assert not opened
    assert not walked
    assert not subprocess_paths
    assert context.command_calls == []


def test_existing_directory_preview_still_blocks_recent_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    context = _context(tmp_path)
    _install_synthetic_protections(monkeypatch, context)
    recent_dir = tmp_path.resolve() / "recent-directory"
    recent_dir.mkdir()
    recent_file = recent_dir / "recent.txt"
    recent_file.write_text("synthetic recent file\n", encoding="utf-8")
    now_ns = 1_797_000_000_000_000_000
    monkeypatch.setattr(msa_delete.time, "time_ns", lambda: now_ns)
    os.utime(recent_file, ns=(now_ns, now_ns))
    list_path = _list_file(context, recent_dir)

    output = io.StringIO()
    code = msa_delete._run_batch(  # pyright: ignore[reportPrivateUsage]
        list_path,
        execute=False,
        runtime=context.runtime(),
        execution_guard=msa_delete.ExecutionGuardSnapshot(None, None, None),
        stdin=io.StringIO(),
        stdout=output,
    )

    assert code == 0
    assert "近期使用" in output.getvalue()
