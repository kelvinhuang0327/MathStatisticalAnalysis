"""Preview and safely execute one file-to-Trash or Git worktree removal.

Usage:
    python tools/msa_delete.py /absolute/path/to/target
    python tools/msa_delete.py --execute /absolute/path/to/target
    python tools/msa_delete.py --from-list /absolute/path/to/targets.txt
    python tools/msa_delete.py --execute --from-list /absolute/path/to/targets.txt

A MERGE_PENDING.json marker protects its whole folder, with one exception: a
released, unmodified, unused clone of the formal replay database that the marker
does not point at may be moved to Trash on its own (not in files-only previews).

The default is a preview. Execution requires an interactive stdin and an exact
``y`` confirmation. There is intentionally no confirmation bypass.
Batch lists contain one absolute path per line; blank lines, comments, and
duplicate paths are ignored. A batch execute asks for confirmation once and
rechecks each target before acting.
"""

# Traditional Chinese CLI copy intentionally uses full-width punctuation.
# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import ast
import fcntl
import hashlib
import json
import os
import plistlib
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from collections import OrderedDict
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone
from pathlib import Path
from typing import TextIO, TypeGuard, cast

if __package__:
    from . import (
        msa_archive_proof,
        msa_scratch_clone_guard,
        msa_stage_superseded,
        msa_update_main,
    )
    from .msa_main_freshness import (
        check_main_freshness,
        check_official_tool_version,
        tool_dependency_change_report,
    )
    from .msa_space_snapshot import private_size_for_path
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools import (
        msa_archive_proof,
        msa_scratch_clone_guard,
        msa_stage_superseded,
        msa_update_main,
    )
    from tools.msa_main_freshness import (
        check_main_freshness,
        check_official_tool_version,
        tool_dependency_change_report,
    )
    from tools.msa_space_snapshot import private_size_for_path

CANONICAL_REPO = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
LOG_ROOT = CANONICAL_REPO / ".task-data/_scratch/msa_delete_log"
LOG_FILE_NAME = "msa_delete.jsonl"
DEFAULT_ORIGIN_REF = "origin/main"
_LABEL_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
_ABSOLUTE_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_:/])/(?!/)[^\s\t\r\n'"`<>|,;()\[\]{}]+""")
_HOME_PATH_RE = re.compile(r"""(?<![A-Za-z0-9_])~/(?!/)[^\s\t\r\n'"`<>|,;()\[\]{}]+""")
_QUOTED_PATH_RE = re.compile(r"""["']((?:/|~/)[^"'\r\n]+)["']""")
_RECENT_USE_WINDOW_NS = 24 * 60 * 60 * 1_000_000_000
_RECENT_CONVERSATION_WINDOW_NS = 48 * 60 * 60 * 1_000_000_000
_MSA_PYTEST_TEMP_NAME_RE = re.compile(r"^msa-pytest\.[A-Za-z0-9]{6}$")
_REGENERABLE_CACHE_DIRECTORIES = frozenset(
    {"__pycache__", ".pytest_cache", ".ruff_cache", ".mypy_cache", "node_modules"}
)
_MERGE_PENDING_NAME = "MERGE_PENDING.json"
_HOLDER_JSON_SUFFIX = ".holder.json"
_SQLITE_HOLDER_SUFFIXES = ("-journal", "-wal", "-shm")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
CONFIRMATION_TIMEOUT_SECONDS = 30 * 60
WORKTREE_REMOVE_BASE_TIMEOUT_SECONDS = 30
WORKTREE_REMOVE_SECONDS_PER_FILE = 1
WORKTREE_REMOVE_MAX_TIMEOUT_SECONDS = 5 * 60
COMMAND_TIMEOUT_RETURN_CODE = 124
PROTECTION_SNAPSHOT_MAX_AGE_SECONDS = 300
PROTECTION_SCAN_TIMEOUT_SECONDS = 120
NEAR_ZERO_RECLAIM_BYTES = 1024 * 1024
_PARSE_CACHE_MAX_ENTRIES = 256
_PARSE_CACHE_MAX_TOTAL_BYTES = 2 * 1024 * 1024
_PARSE_CACHE_MAX_INPUT_BYTES = 64 * 1024
_PRODUCT_REFERENCE_CACHE_MAX_TOTAL_BYTES = 16 * 1024 * 1024
_PRODUCT_REFERENCE_CACHE_BYTES_PER_PATH = 512


CommandRunner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class Runtime:
    repo: Path
    protected_file: Path
    home: Path
    trash: Path
    log_root: Path
    main_checkout: Path | None = None
    origin_ref: str = DEFAULT_ORIGIN_REF
    command_runner: CommandRunner | None = None


@dataclass(frozen=True)
class ExecutionGuardSnapshot:
    delete_script_sha256: str | None
    protected_paths_sha256: str | None
    main_head: str | None
    scratch_clone_guard_sha256: str | None = None
    archive_proof_sha256: str | None = None


@dataclass(frozen=True)
class ExecutionGuardRecheck:
    reason: str | None
    head_advanced: bool
    main_head_execute: str | None


@dataclass(frozen=True)
class ProtectedPath:
    path: Path
    source: str
    container: bool = False


@dataclass(frozen=True)
class _ProductReferenceCacheEntry:
    ref: str | None
    stdout_sha256: bytes
    stdout_size: int
    home: str
    main_checkout_aliases: tuple[str, ...]
    paths: tuple[ProtectedPath, ...]
    estimated_size: int


@dataclass(frozen=True)
class _OriginProductReferenceCacheEntry:
    home: str
    main_checkout_aliases: tuple[str, ...]
    paths: tuple[ProtectedPath, ...]
    estimated_size: int


@dataclass(frozen=True)
class Worktree:
    path: Path
    head: str
    branch: str | None
    dirty: bool
    unpushed: bool
    state_error: str | None = None
    ignored_artifacts: tuple[str, ...] = ()


def _new_protected_paths() -> list[ProtectedPath]:
    return []


def _new_labels() -> set[str]:
    return set()


def _new_worktrees() -> list[Worktree]:
    return []


def _new_open_pr_branches() -> set[str]:
    return set()


def _new_errors() -> list[str]:
    return []


def ignored_status_path(status_line: str) -> str | None:
    """Return the path of a `!! ` status line, or None when it is not one."""
    if not status_line.startswith("!! "):
        return None
    raw_path = status_line[3:]
    if raw_path.startswith('"'):
        try:
            decoded_path = ast.literal_eval(raw_path)
        except (SyntaxError, ValueError):
            return None
        if not isinstance(decoded_path, str):
            return None
        return decoded_path
    return raw_path


def _is_plain_directory(path: Path) -> bool:
    return path.is_dir() and not path.is_symlink()


def _is_plain_file(path: Path) -> bool:
    return path.is_file() and not path.is_symlink()


def _is_regenerable_artifact(path: str, worktree: Path) -> bool:
    """Extra rebuildable kinds; they need the worktree to rule out symlinks."""
    parts = path.rstrip("/").split("/")
    if not parts or any(part in ("", ".", "..") for part in parts):
        return False
    is_directory = path.endswith("/")
    if not is_directory and parts[-1] == ".DS_Store":
        current = worktree
        for part in parts[:-1]:
            current = current / part
            if not _is_plain_directory(current):
                return False
        return _is_plain_file(current / parts[-1])
    if parts[0] == "frontend" and parts[1:2] == ["dist"] and (len(parts) >= 3 or is_directory):
        if not (
            _is_plain_directory(worktree / "frontend")
            and _is_plain_directory(worktree / "frontend" / "dist")
        ):
            return False
        if len(parts) >= 3:
            current = worktree / "frontend" / "dist"
            for part in parts[2:-1]:
                current = current / part
                if not _is_plain_directory(current):
                    return False
            leaf = current / parts[-1]
            return _is_plain_directory(leaf) if is_directory else _is_plain_file(leaf)
        return True
    if is_directory and parts == [".venv"]:
        venv = worktree / ".venv"
        return _is_plain_directory(venv) and _is_plain_file(venv / "pyvenv.cfg")
    return False


def _is_ignored_regenerable_cache_entry(status_line: str, worktree: Path | None = None) -> bool:
    path = ignored_status_path(status_line)
    if path is None:
        return False

    is_directory = path.endswith("/")
    path_parts = path.rstrip("/").split("/")
    if any(part in _REGENERABLE_CACHE_DIRECTORIES for part in path_parts):
        return True
    if worktree is not None and _is_regenerable_artifact(path, worktree):
        return True
    if is_directory:
        return False

    filename = path_parts[-1]
    return filename == ".coverage" or filename.endswith((".pyc", ".pyo"))


def _ignored_artifacts_reason(status_lines: tuple[str, ...]) -> str:
    preview = "、".join(status_lines[:5])
    remaining = len(status_lines) - 5
    if remaining > 0:
        preview += f"、…（另有 {remaining} 項）"
    return f"Git 忽略但仍留存的項目（原因碼 IGNORED_ARTIFACTS）：{preview}"


@dataclass
class ProtectionSnapshot:
    paths: list[ProtectedPath] = field(default_factory=_new_protected_paths)
    labels: set[str] = field(default_factory=_new_labels)
    worktrees: list[Worktree] = field(default_factory=_new_worktrees)
    open_pr_branches: set[str] = field(default_factory=_new_open_pr_branches)
    gh_error: str | None = None
    errors: list[str] = field(default_factory=_new_errors)


def prepare_protected_paths(snapshot: ProtectionSnapshot) -> list[tuple[ProtectedPath, set[Path]]]:
    """Resolve the protected aliases once for a single protection snapshot."""
    return [(protected, _path_aliases(protected.path)) for protected in snapshot.paths]


def protected_overlap(
    path: Path,
    snapshot: ProtectionSnapshot,
    prepared: list[tuple[ProtectedPath, set[Path]]] | None = None,
) -> ProtectedPath | None:
    """Find a protected overlap using the same alias and container rules as deletion."""
    target_aliases = _path_aliases(path)
    entries = (
        iter(prepared)
        if prepared is not None
        else ((protected, _path_aliases(protected.path)) for protected in snapshot.paths)
    )
    for protected, protected_aliases in entries:
        if protected.container:
            overlaps = any(
                _is_ancestor_or_same(candidate, item)
                for candidate in target_aliases
                for item in protected_aliases
            )
        else:
            overlaps = any(
                _paths_overlap(candidate, item)
                for candidate in target_aliases
                for item in protected_aliases
            )
        if overlaps:
            return protected
    return None


@dataclass(frozen=True)
class Decision:
    allowed: bool
    target: str
    path: Path | None
    action: str
    size_bytes: int | None
    reason: str
    file_count: int | None = None


class WorktreeRemovalTimedOut(Exception):
    """A timed out worktree removal may have left a partially removed checkout."""


@dataclass(frozen=True)
class FileSystemEntrySnapshot:
    relative_path: str
    device: int
    inode: int
    mode: int
    links: int
    size: int
    mtime_ns: int
    ctime_ns: int
    flags: int
    kind: str
    content_sha256: str | None = None
    link_target: str | None = None


class TrashMoveFailure(Exception):
    """A failed Trash move with an explicit source and destination safety result."""

    def __init__(
        self,
        source: Path,
        destination: Path,
        reason: str,
        *,
        safe_to_continue: bool,
    ) -> None:
        super().__init__(reason)
        self.source = source
        self.destination = destination
        self.safe_to_continue = safe_to_continue


@dataclass(frozen=True)
class TargetListSnapshot:
    mtime_ns: int
    size: int
    inode: int
    sha256: str
    device: int = 0
    mode: int = 0
    links: int = 0
    ctime_ns: int = 0


@dataclass(frozen=True)
class FilesOnlyTargetSnapshot:
    device: int
    inode: int
    mode: int
    links: int
    size: int
    mtime_ns: int
    ctime_ns: int


@dataclass(frozen=True)
class RecentUseAssessment:
    applicable: bool
    signals: tuple[str, ...] = ()
    error: str | None = None
    unborn_commit_errors: tuple[str, ...] = ()
    recent_48h_signal: str | None = None
    recent_48h_error: str | None = None

    @property
    def recent(self) -> bool:
        return bool(self.signals)

    @property
    def reason(self) -> str:
        return "; ".join(self.signals)


@dataclass(frozen=True)
class PrivateSize:
    files: dict[tuple[int, int], int] | None
    reason: str | None = None

    @property
    def bytes(self) -> int | None:
        return sum(self.files.values()) if self.files is not None else None


def _default_command_runner(
    argv: list[str], *, cwd: Path | None = None, timeout: int = 30
) -> subprocess.CompletedProcess[str]:
    try:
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
    except subprocess.TimeoutExpired as exc:
        return subprocess.CompletedProcess(
            argv, COMMAND_TIMEOUT_RETURN_CODE, "", f"命令逾時（{timeout} 秒）：{exc}"
        )
    except OSError as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


def default_runtime() -> Runtime:
    repo = Path(__file__).resolve().parents[1]
    return Runtime(
        repo=repo,
        protected_file=repo / "tools/protected_paths.txt",
        home=Path.home(),
        trash=Path.home() / ".Trash",
        log_root=LOG_ROOT,
        main_checkout=CANONICAL_REPO,
    )


def _runtime_git_revision(runtime: Runtime, revision: str) -> str | None:
    checkout = runtime.main_checkout or runtime.repo
    runner = runtime.command_runner or _default_command_runner
    result = runner(
        ["git", "-c", "core.fsmonitor=false", "rev-parse", "--verify", revision],
        cwd=checkout,
        timeout=30,
    )
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _runtime_git_commit_id(runtime: Runtime, revision: str) -> str | None:
    """Resolve a revision to its complete commit object ID."""
    checkout = runtime.main_checkout or runtime.repo
    runner = runtime.command_runner or _default_command_runner
    result = runner(
        [
            "git",
            "-c",
            "core.fsmonitor=false",
            "rev-parse",
            "--verify",
            "--end-of-options",
            f"{revision}^{{commit}}",
        ],
        cwd=checkout,
        timeout=30,
    )
    if result.returncode != 0:
        return None
    value = result.stdout.strip()
    return value or None


def _capture_file_sha256(path: Path) -> str | None:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except OSError:
        return None


def _capture_execution_guard(runtime: Runtime) -> ExecutionGuardSnapshot:
    return ExecutionGuardSnapshot(
        delete_script_sha256=_capture_file_sha256(runtime.repo / "tools/msa_delete.py"),
        scratch_clone_guard_sha256=_capture_file_sha256(
            runtime.repo / "tools/msa_scratch_clone_guard.py"
        ),
        protected_paths_sha256=_capture_file_sha256(runtime.protected_file),
        main_head=_runtime_git_revision(runtime, "HEAD"),
        archive_proof_sha256=_capture_file_sha256(runtime.repo / "tools/msa_archive_proof.py"),
    )


def _runtime_git_is_ancestor(runtime: Runtime, ancestor: str, descendant: str) -> bool | None:
    checkout = runtime.main_checkout or runtime.repo
    runner = runtime.command_runner or _default_command_runner
    result = runner(
        [
            "git",
            "-c",
            "core.fsmonitor=false",
            "merge-base",
            "--is-ancestor",
            ancestor,
            descendant,
        ],
        cwd=checkout,
        timeout=30,
    )
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    return None


def _recheck_execution_guard(
    runtime: Runtime, initial: ExecutionGuardSnapshot, output: TextIO
) -> ExecutionGuardRecheck:
    main_checkout = runtime.main_checkout or runtime.repo
    freshness_status = check_main_freshness(
        "msa_delete",
        ["--execute"],
        repo_path=main_checkout,
        stdout=output,
        stderr=output,
    )
    current = _capture_execution_guard(runtime)
    reasons: list[str] = []

    if initial.delete_script_sha256 is None or current.delete_script_sha256 is None:
        reasons.append("無法讀取 tools/msa_delete.py 的 SHA-256")
    elif current.delete_script_sha256 != initial.delete_script_sha256:
        reasons.append("tools/msa_delete.py 的 SHA-256 在確認期間改變")

    clone_guard_hashes_match = (
        initial.scratch_clone_guard_sha256 is not None
        and current.scratch_clone_guard_sha256 is not None
        and current.scratch_clone_guard_sha256 == initial.scratch_clone_guard_sha256
    )
    if initial.scratch_clone_guard_sha256 is None or current.scratch_clone_guard_sha256 is None:
        reasons.append("無法讀取 tools/msa_scratch_clone_guard.py 的 SHA-256")
    elif not clone_guard_hashes_match:
        reasons.append("tools/msa_scratch_clone_guard.py 的 SHA-256 在確認期間改變")

    archive_proof_hashes_match = (
        current.archive_proof_sha256 == initial.archive_proof_sha256
    )
    if not archive_proof_hashes_match:
        reasons.append("tools/msa_archive_proof.py 的 SHA-256 在確認期間改變")

    delete_script_hashes_match = (
        initial.delete_script_sha256 is not None
        and current.delete_script_sha256 is not None
        and current.delete_script_sha256 == initial.delete_script_sha256
    )
    if initial.delete_script_sha256 is None or current.delete_script_sha256 is None:
        # The detailed reason is added above; this value is used by the fast-forward gate.
        delete_script_hashes_match = False

    protected_paths_hashes_match = (
        initial.protected_paths_sha256 is not None
        and current.protected_paths_sha256 is not None
        and current.protected_paths_sha256 == initial.protected_paths_sha256
    )
    if initial.protected_paths_sha256 is None or current.protected_paths_sha256 is None:
        reasons.append("無法讀取 tools/protected_paths.txt 的 SHA-256")
    elif not protected_paths_hashes_match:
        reasons.append("tools/protected_paths.txt 的 SHA-256 在確認期間改變")

    origin_head = _runtime_git_revision(runtime, runtime.origin_ref)
    # A checkout strictly behind origin is acceptable only when every delete-tool
    # dependency is unchanged since the preview. Local commits never are.
    origin_accepted = False
    if current.main_head is None or origin_head is None:
        reasons.append(f"無法確認主 checkout HEAD 與 {runtime.origin_ref}")
    elif current.main_head == origin_head:
        origin_accepted = True
    elif not _runtime_git_is_ancestor(runtime, current.main_head, origin_head):
        reasons.append(f"主 checkout HEAD 不等於 {runtime.origin_ref}")
    else:
        report = (
            tool_dependency_change_report(main_checkout, "msa_delete", since=initial.main_head)
            if initial.main_head is not None
            else None
        )
        if report is None:
            reasons.append("無法判斷刪除工具的相依檔是否改變")
        elif report[1]:
            reasons.append(f"刪除工具的相依檔有變：{'、'.join(report[1])}")
        else:
            origin_accepted = True

    if freshness_status != 0:
        reasons.append("重新 freshness 檢查未通過")

    head_advanced = (
        initial.main_head is not None
        and current.main_head is not None
        and current.main_head != initial.main_head
    )
    if initial.main_head is None or current.main_head is None:
        reasons.append("無法讀取主 checkout 的 HEAD")
    elif head_advanced:
        ancestor_status = _runtime_git_is_ancestor(runtime, initial.main_head, current.main_head)
        if ancestor_status is False:
            reasons.append("目前 HEAD 不是預覽時 HEAD 的後代")
        elif ancestor_status is None:
            reasons.append("無法確認目前 HEAD 是否為預覽時 HEAD 的後代")
        if freshness_status != 0:
            # The freshness failure above already states the failed condition.
            pass
        if not (
            ancestor_status is True
            and origin_accepted
            and freshness_status == 0
            and delete_script_hashes_match
            and clone_guard_hashes_match
            and archive_proof_hashes_match
            and protected_paths_hashes_match
        ):
            reasons.append("主 checkout HEAD 前進未符合逐項重查條件")
        else:
            output.write(
                "主 checkout HEAD 已前進 "
                f"{initial.main_head[:12]}→{current.main_head[:12]}；逐項依新 HEAD 重新檢查\n"
            )
            output.flush()
            return ExecutionGuardRecheck(None, True, current.main_head)
    elif current.main_head != initial.main_head:
        reasons.append("主 checkout 的 HEAD 在確認期間改變")

    if not reasons:
        return ExecutionGuardRecheck(None, False, current.main_head)
    return ExecutionGuardRecheck(
        "；".join(dict.fromkeys(reasons)) + "；請重新預覽後再執行。",
        False,
        current.main_head,
    )


def _holder_sidecars_for_target(
    path: Path,
) -> tuple[list[Path], list[str]]:
    sidecars: set[Path] = set()
    errors: list[str] = []

    if path.name.endswith(_HOLDER_JSON_SUFFIX):
        sidecars.add(path)
    elif path.name.endswith(_SQLITE_HOLDER_SUFFIXES):
        clone_name = path.name
        for suffix in _SQLITE_HOLDER_SUFFIXES:
            if clone_name.endswith(suffix):
                clone_name = clone_name[: -len(suffix)]
                break
        sidecars.add(path.with_name(clone_name + _HOLDER_JSON_SUFFIX))
    else:
        sidecars.add(Path(f"{path}{_HOLDER_JSON_SUFFIX}"))

    if path.is_dir() and not path.is_symlink():

        def on_walk_error(error: OSError) -> None:
            errors.append(str(error))

        for current, _directories, filenames in os.walk(
            path, followlinks=False, onerror=on_walk_error
        ):
            current_path = Path(current)
            sidecars.update(
                current_path / filename
                for filename in filenames
                if filename.endswith(_HOLDER_JSON_SUFFIX)
            )

    existing = sorted(candidate for candidate in sidecars if os.path.lexists(candidate))
    return existing, errors


def _holder_liveness_status(
    manager: DeleteManager, path: Path
) -> tuple[str | None, bool]:
    """Return (blocking_reason, is_active). Only non-active blocks may use archive proof."""
    sidecars, scan_errors = _holder_sidecars_for_target(path)
    if scan_errors:
        return (
            "無法完整掃描目標目錄內的 APFS 複本 holder；fail closed：" + "；".join(scan_errors),
            False,
        )

    scratch_root = (manager.runtime.main_checkout or CANONICAL_REPO) / ".task-data" / "_scratch"
    lease_root = scratch_root / "space-leases"
    for sidecar in sidecars:
        try:
            liveness = msa_scratch_clone_guard.holder_liveness(
                sidecar,
                run_guard_root=scratch_root,
                space_lease_root=lease_root,
            )
        except Exception as exc:
            return (
                f"無法判斷 holder {sidecar} 的存活狀態；fail closed：{type(exc).__name__}: {exc}",
                False,
            )
        if liveness.status == "RELEASED":
            continue
        if liveness.status == "ORPHAN" and not liveness.errors:
            continue

        holder = liveness.holder or "未知"
        if liveness.status == "ACTIVE":
            evidence_parts: list[str] = []
            for evidence in liveness.evidence:
                source = evidence.get("source", "unknown")
                if source in {"pid", "owner_pid"}:
                    evidence_parts.append(f"{source} PID={evidence.get('pid', '未知')}")
                elif source == "run_guard":
                    evidence_parts.append(f"run-guard={evidence.get('holder_code', holder)}")
                elif source == "space_lease":
                    evidence_parts.append(f"lease={evidence.get('holder', holder)}")
                else:
                    evidence_parts.append(f"{source}={dict(evidence)}")
            evidence_text = "、".join(evidence_parts) or "存活證據格式缺漏"
            return (
                f"使用中的 APFS 複本受保護：holder={holder}；"
                f"證據：{evidence_text}；sidecar={sidecar}。",
                True,
            )

        detail = "；".join(liveness.errors) or "沒有可用的存活證據"
        return (
            f"無法安全判斷 APFS 複本 holder={holder}（{liveness.status}）；"
            f"fail closed：{detail}；sidecar={sidecar}。",
            False,
        )
    return None, False


def _read_confirmation(input_stream: TextIO) -> str | None:
    """Read one confirmation line, returning None when the prompt expires."""
    completed = threading.Event()
    result: dict[str, str | Exception] = {}

    def read_line() -> None:
        try:
            result["line"] = input_stream.readline()
        except Exception as exc:
            result["error"] = exc
        finally:
            completed.set()

    threading.Thread(target=read_line, daemon=True).start()
    if not completed.wait(CONFIRMATION_TIMEOUT_SECONDS):
        return None
    error = result.get("error")
    if isinstance(error, Exception):
        raise error
    line = result.get("line")
    return line if isinstance(line, str) else ""


class DeleteManager:
    """Safety checks and actions, with runtime paths injectable for tests."""

    def __init__(
        self,
        runtime: Runtime,
        execution_guard: ExecutionGuardSnapshot | None = None,
        archive_proof_dirs: Iterable[Path] = (),
    ):
        self.runtime = runtime
        self.execution_guard = execution_guard
        self.command_runner = runtime.command_runner or _default_command_runner
        proof_dirs = tuple(archive_proof_dirs)
        self._archive_proof_index: msa_archive_proof.ArchiveProofIndex | None = (
            msa_archive_proof.ArchiveProofIndex(proof_dirs) if proof_dirs else None
        )
        self._archive_proofs: dict[Path, msa_archive_proof.ArchiveProofResult] = {}
        self._archive_proof_cache: dict[Path, msa_archive_proof.ArchiveProofResult] = {}
        self._archive_lsof_paths: set[str] | None = None
        self._archive_lsof_error: str | None = None
        self.recent_conversation_paths: set[str] = set()
        self._recent_conversation_targets: set[str] = set()
        self.recent_conversation_error: str | None = None
        self.recent_use_assessments: dict[str, RecentUseAssessment] = {}
        self.private_sizes: dict[str, PrivateSize] = {}
        self._files_only_scan_roots: tuple[tuple[Path, str], ...] | None = None
        self._files_only_scan_roots_error: str | None = None
        self._files_only_scan_aliases: tuple[Path, ...] | None = None
        self._files_only_scan_aliases_error: str | None = None
        self._files_only_worktree_roots: tuple[Path, ...] | None = None
        self._files_only_worktree_error: str | None = None
        self._batch_cache_enabled = False
        self._superseded_batch: list[Path] = []
        self._superseded_hashes: dict[Path, tuple[tuple[int, ...], str]] = {}
        self._superseded_markers: dict[Path, tuple[Path, ...]] = {}
        self._released_clone_proofs: dict[Path, tuple[str, ...]] = {}
        self._batch_protections: ProtectionSnapshot | None = None
        self._batch_snapshot_at = 0.0
        self._batch_worktree_list: subprocess.CompletedProcess[str] | None = None
        self._batch_worktree_entries: list[dict[str, str]] | None = None
        self._worktree_process_assessments: dict[
            Path, list[msa_update_main.ProcessAssessment]
        ] | None = None
        self._batch_path_index: tuple[dict[Path, int], dict[Path, int]] | None = None
        self._scan_timeout_override: int | None = None
        self.main_head_advanced = False
        self.main_head_execute: str | None = None
        # Cache only successful pure path-text parses. All source reads and
        # time-sensitive checks still run for every target and execution recheck.
        self._path_parse_cache: OrderedDict[tuple[str, bytes, str], tuple[Path, ...]] = (
            OrderedDict()
        )
        self._path_parse_cache_bytes = 0
        self._path_parse_cache_hits = 0
        self._path_parse_cache_misses = 0
        self._path_parse_cache_bypasses = 0
        self._product_reference_cache: dict[str, _ProductReferenceCacheEntry] = {}
        self._product_reference_cache_bytes = 0
        self._product_reference_cache_hits = 0
        self._product_reference_cache_misses = 0
        self._product_reference_cache_enabled = True
        self._origin_product_reference_cache: OrderedDict[
            str, _OriginProductReferenceCacheEntry
        ] = OrderedDict()
        self._origin_product_reference_cache_bytes = 0
        self._origin_product_reference_cache_hits = 0
        self._origin_product_reference_cache_misses = 0

    def _processes_using_worktree(
        self, path: Path
    ) -> list[msa_update_main.ProcessAssessment]:
        if self._worktree_process_assessments is None:
            targets = [path]
            if self._batch_cache_enabled and self._batch_worktree_entries is not None:
                targets = [
                    Path(entry["worktree"])
                    for entry in self._batch_worktree_entries
                    if entry.get("worktree")
                ]
            self._worktree_process_assessments = msa_update_main.inspect_processes_by_checkout(
                targets
            )
        return [
            item
            for item in self._worktree_process_assessments.get(path.resolve(), [])
            if item.category != "只用到虛擬環境或資料夾路徑"
        ]

    def _run_retryable_scan(
        self,
        argv: list[str],
        *,
        cwd: Path,
        success_codes: tuple[int, ...] = (0,),
    ) -> subprocess.CompletedProcess[str]:
        def run_scan() -> subprocess.CompletedProcess[str]:
            previous_override = self._scan_timeout_override
            self._scan_timeout_override = PROTECTION_SCAN_TIMEOUT_SECONDS
            try:
                return self._run(argv, cwd=cwd)
            finally:
                self._scan_timeout_override = previous_override

        result = run_scan()
        if result.returncode != COMMAND_TIMEOUT_RETURN_CODE:
            return result

        retry = run_scan()
        if retry.returncode in success_codes:
            return retry
        note = "I/O 逾時，可稍後重跑。"
        stderr = retry.stderr.rstrip()
        if note not in stderr:
            stderr = f"{stderr}；{note}" if stderr else note
        return subprocess.CompletedProcess(retry.args, retry.returncode, retry.stdout, stderr)

    def _cached_path_references(self, source_kind: str, raw: bytes) -> tuple[Path, ...]:
        """Reuse parsing only when the exact successfully read bytes match."""
        if len(raw) > _PARSE_CACHE_MAX_INPUT_BYTES:
            self._path_parse_cache_bypasses += 1
            return tuple(_paths_in_text(raw.decode("utf-8"), self.runtime.home))

        home_key = str(self.runtime.home)
        key = (source_kind, raw, home_key)
        cached = self._path_parse_cache.get(key)
        if cached is not None:
            self._path_parse_cache.move_to_end(key)
            self._path_parse_cache_hits += 1
            return cached

        self._path_parse_cache_misses += 1
        parsed = tuple(_paths_in_text(raw.decode("utf-8"), self.runtime.home))
        entry_bytes = (
            len(source_kind.encode("utf-8"))
            + len(raw)
            + len(home_key.encode("utf-8"))
            + sum(len(str(path).encode("utf-8")) for path in parsed)
        )
        if entry_bytes <= _PARSE_CACHE_MAX_TOTAL_BYTES:
            self._path_parse_cache[key] = parsed
            self._path_parse_cache_bytes += entry_bytes
            while (
                len(self._path_parse_cache) > _PARSE_CACHE_MAX_ENTRIES
                or self._path_parse_cache_bytes > _PARSE_CACHE_MAX_TOTAL_BYTES
            ):
                old_key, old_value = self._path_parse_cache.popitem(last=False)
                self._path_parse_cache_bytes -= (
                    len(old_key[0].encode("utf-8"))
                    + len(old_key[1])
                    + len(old_key[2].encode("utf-8"))
                    + sum(len(str(path).encode("utf-8")) for path in old_value)
                )
        else:
            self._path_parse_cache_bypasses += 1
        return parsed

    def _reset_batch_snapshot(self) -> None:
        self._batch_protections = None
        self._batch_snapshot_at = 0.0
        self._batch_worktree_list = None
        self._batch_worktree_entries = None
        self._batch_path_index = None
        self._files_only_worktree_roots = None
        self._files_only_worktree_error = None
        self._files_only_scan_roots = None
        self._files_only_scan_roots_error = None
        self._files_only_scan_aliases = None
        self._files_only_scan_aliases_error = None

    def _clear_archive_proof_caches(self) -> None:
        if self._archive_proof_index is not None:
            self._archive_proof_index.clear_caches()
        self._archive_proof_cache.clear()
        self._archive_lsof_paths = None
        self._archive_lsof_error = None

    def _verify_archive_proof(self, path: Path) -> msa_archive_proof.ArchiveProofResult:
        if self._archive_proof_index is None:
            return msa_archive_proof.ArchiveProofResult(
                verified=False, error="未提供 --archive-proof。"
            )
        key = _lexical_absolute(path)
        cached = self._archive_proof_cache.get(key)
        if cached is not None:
            return cached
        scratch_root = (self.runtime.main_checkout or CANONICAL_REPO) / ".task-data" / "_scratch"
        result = self._archive_proof_index.verify_target(key, scratch_root=scratch_root)
        self._archive_proof_cache[key] = result
        return result

    def _archive_proof_open_process_reason(self, path: Path) -> str | None:
        if self._archive_lsof_paths is None and self._archive_lsof_error is None:
            lsof_bin = shutil.which("lsof")
            if lsof_bin is None:
                self._archive_lsof_error = "找不到 lsof，無法確認目標是否正被程式使用"
            else:
                result = self._run([lsof_bin, "-Fn"], cwd=self.runtime.repo, timeout=60)
                if result.returncode not in {0, 1}:
                    self._archive_lsof_error = (
                        f"lsof 執行失敗（{_command_error(result)}），無法確認目標是否使用中"
                    )
                else:
                    opened: set[str] = set()
                    for line in result.stdout.splitlines():
                        if line.startswith("n/") and len(line) > 1:
                            opened.add(line[1:])
                    self._archive_lsof_paths = opened
        if self._archive_lsof_error:
            return f"無法安全確認使用中的程式（lsof）；fail closed：{self._archive_lsof_error}。"
        opened_paths = self._archive_lsof_paths or set()
        target_aliases = _path_aliases(path)
        prefixes = tuple(str(alias).rstrip("/") + "/" for alias in target_aliases)
        exact = {str(alias) for alias in target_aliases}
        for opened_path in opened_paths:
            if opened_path in exact or opened_path.startswith(prefixes):
                return f"目標有使用中的程式開啟檔案（lsof）：{opened_path}。"
        return None

    def _invalidate_head_dependent_caches(self) -> list[str]:
        self._reset_batch_snapshot()
        self._clear_archive_proof_caches()
        self.recent_use_assessments.clear()
        self.recent_conversation_paths.clear()
        self._recent_conversation_targets.clear()
        self.recent_conversation_error = None
        self.private_sizes.clear()
        return [
            "批次保護快取清空；工作樹 git grep 逐項重掃，origin 解析快取依完整 commit id 重用",
            "預覽索引與 worktree 清單（_batch_path_index、_batch_worktree_list、"
            "_batch_worktree_entries）：清空，逐項重建",
            "files-only 掃描根目錄、連結與 worktree 根目錄：清空，重新掃描",
            "recent_use_assessments 與近期對話路徑快取：清空，逐項重新評估並刷新對話路徑",
            "private_sizes：清空，逐項重新量測",
        ]

    def _worktree_list(self) -> subprocess.CompletedProcess[str]:
        if self._batch_cache_enabled and self._batch_worktree_list is not None:
            return self._batch_worktree_list
        result = self._run_retryable_scan(
            ["git", "-C", str(self.runtime.repo), "worktree", "list", "--porcelain"],
            cwd=self.runtime.repo,
        )
        if self._batch_cache_enabled:
            self._batch_worktree_list = result
        return result

    def _worktree_entries(self) -> list[dict[str, str]]:
        if self._batch_cache_enabled and self._batch_worktree_entries is not None:
            return self._batch_worktree_entries
        result = self._worktree_list()
        if result.returncode != 0:
            raise RuntimeError(_command_error(result))
        entries: list[dict[str, str]] = []
        current: dict[str, str] = {}
        for line in [*result.stdout.splitlines(), ""]:
            if not line:
                if current:
                    entries.append(current)
                    current = {}
                continue
            key, separator, value = line.partition(" ")
            if separator:
                current[key] = value
        if self._batch_cache_enabled:
            self._batch_worktree_entries = entries
        return entries

    def _protected_overlap(self, path: Path, snapshot: ProtectionSnapshot) -> ProtectedPath | None:
        if not self._batch_cache_enabled:
            return protected_overlap(path, snapshot)
        if self._batch_path_index is None:
            descendants: dict[Path, int] = {}
            non_containers: dict[Path, int] = {}
            for index, protected in enumerate(snapshot.paths):
                for alias in _path_aliases(protected.path):
                    for parent in (alias, *alias.parents):
                        descendants.setdefault(parent, index)
                    if not protected.container:
                        non_containers.setdefault(alias, index)
            self._batch_path_index = descendants, non_containers
        descendants, non_containers = self._batch_path_index
        first_match = len(snapshot.paths)
        for alias in _path_aliases(path):
            descendant_match = descendants.get(alias)
            if descendant_match is not None and descendant_match < first_match:
                first_match = descendant_match
                if first_match == 0:
                    return snapshot.paths[0]
            for parent in (alias, *alias.parents):
                non_container_match = non_containers.get(parent)
                if non_container_match is not None and non_container_match < first_match:
                    first_match = non_container_match
                    if first_match == 0:
                        return snapshot.paths[0]
        return snapshot.paths[first_match] if first_match < len(snapshot.paths) else None

    def cache_recent_use_assessment(self, target: str, assessment: RecentUseAssessment) -> None:
        key = str(_lexical_absolute(Path(target).expanduser()))
        self.recent_use_assessments[key] = assessment

    def prepare_recent_conversation_paths(
        self,
        targets: Iterable[str],
        *,
        now_ns: int | None = None,
        refresh: bool = False,
    ) -> None:
        normalized = {str(_lexical_absolute(Path(target).expanduser())) for target in targets}
        if refresh:
            self.recent_conversation_paths.clear()
            self._recent_conversation_targets.clear()
            self.recent_conversation_error = None
        missing = normalized - self._recent_conversation_targets
        if not missing or self.recent_conversation_error:
            return
        matches, error = _recent_conversation_path_matches(
            self, missing, now_ns=now_ns or time.time_ns()
        )
        self.recent_conversation_paths.update(matches)
        self._recent_conversation_targets.update(missing)
        self.recent_conversation_error = error

    def run_command(
        self, argv: list[str], *, cwd: Path | None = None
    ) -> subprocess.CompletedProcess[str]:
        return self._run(argv, cwd=cwd)

    def _files_only_scan_source_reason(self, target: Path) -> str | None:
        if self._files_only_scan_roots_error:
            return "無法安全確認保護掃描來源：" + self._files_only_scan_roots_error
        target_aliases = _path_aliases(target)

        def blocked_by_root(
            roots_to_check: Iterable[tuple[Path, str]],
        ) -> str | None:
            for root, source in roots_to_check:
                if any(
                    _paths_overlap(target_alias, root_alias)
                    for target_alias in target_aliases
                    for root_alias in _path_aliases(root)
                ):
                    return f"目標位於 {source} 讀取範圍；純檔案預覽拒絕讀取目標內容。"
            return None

        roots = self._files_only_scan_roots
        if roots is None:
            main_checkout = self.runtime.main_checkout or CANONICAL_REPO
            roots_list = [
                (self.runtime.repo / "src/lottolab", "產品程式掃描"),
                (self.runtime.repo / "tools", "工具程式掃描"),
                (main_checkout / "data/databases", "資料庫保護映射掃描"),
                (
                    self.runtime.home / "Library/LaunchAgents",
                    "LaunchAgent 保護掃描",
                ),
                (self.runtime.protected_file, "保護清單讀取"),
            ]
            known_source_reason = blocked_by_root(roots_list)
            if known_source_reason:
                return known_source_reason

            for source_root, source in (
                (self.runtime.repo / "src/lottolab", "產品程式掃描"),
                (self.runtime.repo / "tools", "工具程式掃描"),
                (
                    main_checkout / "data/databases",
                    "資料庫保護映射掃描",
                ),
                (
                    self.runtime.home / "Library/LaunchAgents",
                    "LaunchAgent 保護掃描",
                ),
            ):
                try:
                    source_info = _lstat_without_symlink_components(source_root)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError) as exc:
                    self._files_only_scan_roots_error = f"無法檢查 {source} 路徑：{exc}"
                    return "無法安全確認保護掃描來源：" + self._files_only_scan_roots_error
                if not stat.S_ISDIR(source_info.st_mode):
                    self._files_only_scan_roots_error = f"保護掃描來源不是一般目錄：{source_root}"
                    return "無法安全確認保護掃描來源：" + self._files_only_scan_roots_error

            try:
                protected_info = _lstat_without_symlink_components(self.runtime.protected_file)
            except FileNotFoundError:
                protected_info = None
            except (OSError, ValueError) as exc:
                self._files_only_scan_roots_error = f"無法安全檢查保護清單：{exc}"
                return "無法安全確認保護掃描來源：" + self._files_only_scan_roots_error
            if protected_info is not None and (
                not stat.S_ISREG(protected_info.st_mode) or protected_info.st_nlink != 1
            ):
                self._files_only_scan_roots_error = (
                    f"保護清單不是唯一的一般檔案：{self.runtime.protected_file}"
                )
                return "無法安全確認保護掃描來源：" + self._files_only_scan_roots_error

            locations_path = main_checkout / "data/databases/database-locations.json"
            try:
                locations_info = _lstat_without_symlink_components(locations_path)
                if not stat.S_ISREG(locations_info.st_mode) or locations_info.st_nlink != 1:
                    self._files_only_scan_roots_error = (
                        f"資料庫保護映射不是唯一的一般檔案：{locations_path}"
                    )
                    return "無法安全確認保護掃描來源：" + self._files_only_scan_roots_error
                locations_payload: object = json.loads(locations_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                locations_payload = None
            except (OSError, UnicodeError, ValueError, json.JSONDecodeError) as exc:
                self._files_only_scan_roots_error = f"無法確認資料庫保護映射讀取路徑：{exc}"
                return self._files_only_scan_roots_error

            map_path: Path | None = None
            if locations_payload is not None:
                if not _is_string_keyed_dict(locations_payload):
                    self._files_only_scan_roots_error = f"資料庫保護映射格式無效：{locations_path}"
                    return self._files_only_scan_roots_error
                map_reference = locations_payload.get("source_to_target_map")
                if not isinstance(map_reference, str) or not map_reference:
                    self._files_only_scan_roots_error = (
                        f"source_to_target_map 無效：{locations_path}"
                    )
                    return self._files_only_scan_roots_error
                map_path = (
                    self.runtime.home / map_reference[2:]
                    if map_reference.startswith("~/")
                    else Path(map_reference)
                )
                if not map_path.is_absolute():
                    map_path = locations_path.parent / map_path
                roots_list.append((map_path, "資料庫映射檔讀取"))
            map_source_reason = blocked_by_root(roots_list)
            if map_source_reason:
                return map_source_reason
            if map_path is not None:
                try:
                    map_info = _lstat_without_symlink_components(map_path)
                except (OSError, ValueError) as exc:
                    self._files_only_scan_roots_error = f"無法安全檢查資料庫映射檔：{exc}"
                    return "無法安全確認保護掃描來源：" + self._files_only_scan_roots_error
                if not stat.S_ISREG(map_info.st_mode) or map_info.st_nlink != 1:
                    self._files_only_scan_roots_error = (
                        f"資料庫映射檔不是唯一的一般檔案：{map_path}"
                    )
                    return "無法安全確認保護掃描來源：" + self._files_only_scan_roots_error
            roots = tuple(roots_list)
            self._files_only_scan_roots = roots

        source_reason = blocked_by_root(roots)
        if source_reason:
            return source_reason

        if self._files_only_scan_aliases_error:
            return "無法安全確認保護掃描連結：" + self._files_only_scan_aliases_error
        aliases = self._files_only_scan_aliases
        if aliases is None:
            aliases_list: list[Path] = []
            for source_root in (
                self.runtime.repo / "src/lottolab",
                self.runtime.repo / "tools",
                self.runtime.home / "Library/LaunchAgents",
            ):
                try:
                    source_info = _lstat_without_symlink_components(source_root)
                except FileNotFoundError:
                    continue
                except (OSError, ValueError) as exc:
                    self._files_only_scan_aliases_error = str(exc)
                    return "無法安全確認保護掃描連結：" + self._files_only_scan_aliases_error
                if not stat.S_ISDIR(source_info.st_mode):
                    self._files_only_scan_aliases_error = f"不是一般目錄：{source_root}"
                    return "無法安全確認保護掃描連結：" + self._files_only_scan_aliases_error
                pending = [source_root]
                try:
                    while pending:
                        current = pending.pop()
                        with os.scandir(current) as entries:
                            for entry in entries:
                                entry_path = Path(entry.path)
                                entry_info = entry.stat(follow_symlinks=False)
                                if stat.S_ISLNK(entry_info.st_mode):
                                    aliases_list.extend(_path_aliases(entry_path))
                                elif stat.S_ISDIR(entry_info.st_mode):
                                    pending.append(entry_path)
                except OSError as exc:
                    self._files_only_scan_aliases_error = str(exc)
                    return "無法安全確認保護掃描連結：" + self._files_only_scan_aliases_error
            aliases = tuple(aliases_list)
            self._files_only_scan_aliases = aliases

        if any(
            _paths_overlap(target_alias, alias)
            for target_alias in target_aliases
            for alias in aliases
        ):
            return "目標與保護掃描中的符號連結別名重疊；拒絕讀取目標內容。"
        return None

    def _files_only_worktree_reason(self, target: Path) -> str | None:
        if self._files_only_worktree_error:
            return "無法確認 worktree 路徑：" + self._files_only_worktree_error
        roots = self._files_only_worktree_roots
        if roots is None:
            result = self._worktree_list()
            if result.returncode != 0:
                self._files_only_worktree_error = _command_error(result)
                return "無法確認 worktree 路徑：" + self._files_only_worktree_error
            parsed: list[Path] = []
            for line in result.stdout.splitlines():
                if line.startswith("worktree "):
                    raw_path = line.removeprefix("worktree ")
                    worktree_path = Path(raw_path)
                    if not worktree_path.is_absolute():
                        self._files_only_worktree_error = f"worktree 路徑不是絕對路徑：{raw_path}"
                        return "無法確認 worktree 路徑：" + self._files_only_worktree_error
                    parsed.append(worktree_path)
            if not parsed:
                self._files_only_worktree_error = "git worktree list 沒有回傳路徑。"
                return "無法確認 worktree 路徑：" + self._files_only_worktree_error
            roots = tuple(parsed)
            self._files_only_worktree_roots = roots

        if self._files_only_worktree_error:
            return "無法確認 worktree 路徑：" + self._files_only_worktree_error

        main_aliases = _path_aliases(self.runtime.main_checkout or CANONICAL_REPO)
        target_aliases = _path_aliases(target)
        for root in roots:
            root_aliases = _path_aliases(root)
            if root_aliases & main_aliases:
                continue
            if any(
                _paths_overlap(target_alias, root_alias)
                for target_alias in target_aliases
                for root_alias in root_aliases
            ):
                return f"目標位於 Git worktree {root}；純檔案預覽不讀取 worktree 檔案狀態。"
        return None

    def record(
        self, decision: Decision, result: str, *, extra: dict[str, str] | None = None
    ) -> int:
        return self._record(decision, result, extra=extra)

    def execute_action(self, decision: Decision) -> tuple[str, str]:
        return self._execute(decision)

    def print_decision(self, decision: Decision, output: TextIO) -> None:
        self._print_decision(decision, output)

    def print_result(self, decision: Decision, output: TextIO) -> None:
        self._print_result(decision, output)

    def _run(
        self,
        argv: list[str],
        *,
        cwd: Path | None = None,
        timeout: int | None = None,
    ) -> subprocess.CompletedProcess[str]:
        command = list(argv)
        if command and command[0] == "git" and "-c" not in command:
            # Prevent global fsmonitor settings from launching one daemon per worktree.
            command[1:1] = ["-c", "core.fsmonitor=false"]
        resolved_timeout = timeout
        if resolved_timeout is None:
            resolved_timeout = self._scan_timeout_override or 30
        return self.command_runner(
            command,
            cwd=cwd or self.runtime.repo,
            timeout=resolved_timeout,
        )

    def run(
        self,
        target: str,
        *,
        execute: bool = False,
        stdin: TextIO | None = None,
        stdout: TextIO | None = None,
    ) -> int:
        input_stream = stdin or sys.stdin
        output_stream = stdout or sys.stdout
        execution_guard = self.execution_guard or _capture_execution_guard(self.runtime)
        self.execution_guard = execution_guard
        decision = self.evaluate(target)

        if execute and not _is_interactive(input_stream):
            decision = Decision(
                allowed=False,
                target=target,
                path=decision.path,
                action=decision.action,
                size_bytes=decision.size_bytes,
                reason="--execute 拒絕：stdin 不是互動終端，無法確認。",
            )
        elif (
            execute
            and decision.allowed
            and decision.action
            in {
                "trash_file",
                "trash_directory",
            }
        ):
            trash_error = _trash_write_preflight(self.runtime.trash)
            if trash_error:
                decision = Decision(
                    allowed=False,
                    target=decision.target,
                    path=decision.path,
                    action=decision.action,
                    size_bytes=decision.size_bytes,
                    reason=trash_error,
                )

        self._print_decision(decision, output_stream)
        if not execute:
            _write_batch_summary([target], [decision], output_stream, self.private_sizes)
            return self._record(decision, "PREVIEW_ONLY" if decision.allowed else "BLOCKED")
        if not decision.allowed:
            return self._record(decision, "BLOCKED")

        _write_confirmation_summary([target], [decision], output_stream, self.private_sizes)
        output_stream.write("請輸入 y 確認執行：")
        output_stream.flush()
        confirmation = _read_confirmation(input_stream)
        if confirmation is None:
            expired = Decision(
                allowed=False,
                target=decision.target,
                path=decision.path,
                action=decision.action,
                size_bytes=decision.size_bytes,
                reason=(f"確認逾時（{CONFIRMATION_TIMEOUT_SECONDS} 秒未回應）；沒有變更目標。"),
            )
            self._print_result(expired, output_stream)
            return self._record(expired, "CONFIRMATION_TIMED_OUT")
        if confirmation.strip() != "y":
            declined = Decision(
                allowed=False,
                target=decision.target,
                path=decision.path,
                action=decision.action,
                size_bytes=decision.size_bytes,
                reason="未輸入小寫 y；沒有變更目標。",
            )
            self._print_result(declined, output_stream)
            return self._record(declined, "CONFIRMATION_DECLINED")

        guard_recheck = _recheck_execution_guard(self.runtime, execution_guard, output_stream)
        if guard_recheck.reason is not None:
            stale = Decision(
                allowed=False,
                target=decision.target,
                path=decision.path,
                action=decision.action,
                size_bytes=decision.size_bytes,
                reason=guard_recheck.reason,
            )
            self._print_result(stale, output_stream)
            return self._record(stale, "BLOCKED_ON_RECHECK")

        if guard_recheck.head_advanced:
            self.main_head_advanced = True
            self.main_head_execute = guard_recheck.main_head_execute
            invalidated = self._invalidate_head_dependent_caches()
            output_stream.write("已作廢依舊 HEAD 建立的快取：\n")
            for cache_name in invalidated:
                output_stream.write(f"- {cache_name}\n")
            self.prepare_recent_conversation_paths({target}, refresh=True)

        # Rebuild every protection source after confirmation, immediately before action.
        preview_proofs = dict(self._archive_proofs)
        self._superseded_hashes.clear()
        self._clear_archive_proof_caches()
        self._archive_proofs.clear()
        self._worktree_process_assessments = None
        current = self.evaluate(target)
        if not current.allowed or current.action != decision.action:
            self._print_result(current, output_stream)
            return self._record(current, "BLOCKED_ON_RECHECK")
        if current.path is not None and current.path in preview_proofs:
            prev_proof = preview_proofs[current.path]
            curr_proof = self._archive_proofs.get(current.path)
            if (
                curr_proof is None
                or not curr_proof.verified
                or curr_proof.marker_snapshot != prev_proof.marker_snapshot
                or curr_proof.file_count != prev_proof.file_count
                or curr_proof.total_size_bytes != prev_proof.total_size_bytes
                or current.size_bytes != decision.size_bytes
            ):
                changed = Decision(
                    allowed=False,
                    target=current.target,
                    path=current.path,
                    action="none",
                    size_bytes=current.size_bytes,
                    reason="確認後封存證明、標記或檔案大小已改變；拒絕執行。",
                )
                self._print_result(changed, output_stream)
                return self._record(changed, "BLOCKED_ON_RECHECK")

        try:
            outcome, detail = self._execute(current)
        except WorktreeRemovalTimedOut as exc:
            timed_out = Decision(
                allowed=False,
                target=current.target,
                path=current.path,
                action=current.action,
                size_bytes=current.size_bytes,
                reason=str(exc),
                file_count=current.file_count,
            )
            self._print_result(timed_out, output_stream)
            return self._record(timed_out, "WORKTREE_REMOVE_TIMED_OUT")
        except (OSError, shutil.Error) as exc:
            failed = Decision(
                allowed=False,
                target=current.target,
                path=current.path,
                action=current.action,
                size_bytes=current.size_bytes,
                reason=f"執行回報失敗，請確認目標目前狀態：{exc}",
            )
            self._print_result(failed, output_stream)
            return self._record(failed, "EXECUTION_FAILED")

        completed = Decision(
            allowed=True,
            target=current.target,
            path=current.path,
            action=current.action,
            size_bytes=current.size_bytes,
            reason=detail,
        )
        self._print_result(completed, output_stream)
        return self._record(completed, outcome, extra={"detail": detail})

    def evaluate(self, target: str, *, files_only_preview: bool = False) -> Decision:
        if (
            self._batch_cache_enabled
            and self._batch_protections is not None
            and time.monotonic() - self._batch_snapshot_at >= PROTECTION_SNAPSHOT_MAX_AGE_SECONDS
        ):
            self._reset_batch_snapshot()
        if not target or "\n" in target or "\r" in target:
            return Decision(
                False, target, None, "none", None, "目標必須是單一非空路徑或 launchd label。"
            )

        if _LABEL_RE.fullmatch(target) and not Path(target).is_absolute():
            snapshot = self._collect_protections()
            if target in snapshot.labels:
                return Decision(
                    False, target, None, "none", None, f"launchd label 受保護：{target}"
                )
            return Decision(
                False,
                target,
                None,
                "none",
                None,
                "目標不是檔案系統路徑；此指令不移除 launchd label。",
            )

        requested = Path(target).expanduser()
        if not requested.is_absolute():
            requested = self.runtime.repo / requested
        path = _lexical_absolute(requested)
        files_only_snapshot: FilesOnlyTargetSnapshot | None = None
        if files_only_preview:
            try:
                files_only_snapshot = _files_only_target_snapshot(path)
            except (OSError, ValueError) as exc:
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    None,
                    f"純檔案預覽拒絕不安全目標：{exc}",
                )
        elif not os.path.lexists(path):
            return Decision(False, target, path, "none", None, "目標不存在。")

        def files_only_changed() -> str | None:
            if files_only_snapshot is None:
                return None
            try:
                current = _files_only_target_snapshot(path)
            except (OSError, ValueError) as exc:
                return f"純檔案預覽期間目標改變或無法確認：{exc}"
            if current != files_only_snapshot:
                return "純檔案預覽期間目標中繼資料改變；拒絕使用。"
            return None

        size_bytes: int | None = None
        target_aliases = _path_aliases(path)
        main_checkout = _resolved(self.runtime.main_checkout or CANONICAL_REPO)
        if _is_ancestor_or_same(path, main_checkout):
            return Decision(
                False,
                target,
                path,
                "none",
                size_bytes,
                "主 checkout 本身或包含主 checkout 的上層目錄受保護。",
            )

        self._archive_proofs.pop(path, None)
        used_archive_proof: msa_archive_proof.ArchiveProofResult | None = None
        archive_relaxed: list[str] = []

        holder_reason, holder_is_active = _holder_liveness_status(self, path)
        if holder_reason:
            if holder_is_active or files_only_preview or self._archive_proof_index is None:
                return Decision(False, target, path, "none", size_bytes, holder_reason)
            proof = self._verify_archive_proof(path)
            if not proof.verified:
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    size_bytes,
                    f"{holder_reason}；封存證明未通過：{proof.error}",
                )
            used_archive_proof = proof
            archive_relaxed.append("含 .holder.json")

        scratch_root = (self.runtime.main_checkout or CANONICAL_REPO) / ".task-data" / "_scratch"
        changed_reason = files_only_changed()
        if changed_reason:
            return Decision(False, target, path, "none", size_bytes, changed_reason)

        if files_only_preview:
            merge_pending_reason, merge_pending_error = _merge_pending_guard(
                path, scratch_root, scratch_root / "merge_pending_audit" / "merged_verified.json",
                runtime=self.runtime, files_only_preview=True,
            )
        else:
            proof_markers: list[Path] = []
            released_proof: list[str] = []
            merge_pending_reason, merge_pending_error = _merge_pending_guard(
                path, scratch_root, scratch_root / "merge_pending_audit" / "merged_verified.json",
                runtime=self.runtime, batch=self._superseded_batch,
                hash_cache=self._superseded_hashes, proof_markers=proof_markers,
                released_proof=released_proof,
            )
            self._superseded_markers[path] = tuple(proof_markers)
            if not merge_pending_reason and not merge_pending_error:
                previous = self._released_clone_proofs.get(path)
                if previous is not None and previous != tuple(released_proof):
                    merge_pending_reason = "預覽後複本或待合併標記已改變；請重新預覽。"
                elif released_proof:
                    self._released_clone_proofs[path] = tuple(released_proof)
        if merge_pending_reason:
            if not files_only_preview and self._archive_proof_index is not None:
                proof = used_archive_proof or self._verify_archive_proof(path)
                if proof.verified:
                    used_archive_proof = proof
                    archive_relaxed.append("含 MERGE_PENDING.json")
                    merge_pending_reason = None
                else:
                    merge_pending_reason = f"{merge_pending_reason}；封存證明未通過：{proof.error}"
            if merge_pending_reason:
                return Decision(False, target, path, "none", size_bytes, merge_pending_reason)
        if merge_pending_error:
            return Decision(
                False,
                target,
                path,
                "none",
                size_bytes,
                "無法完整檢查待合併暫存庫標記：" + merge_pending_error,
            )

        trash_aliases = _path_aliases(self.runtime.trash)
        if any(
            _paths_overlap(candidate, protected)
            for candidate in target_aliases
            for protected in trash_aliases
        ):
            return Decision(
                False,
                target,
                path,
                "none",
                size_bytes,
                "目標是 Trash 或包含 Trash；拒絕移動 Trash 本身或其上層。",
            )

        log_aliases = _path_aliases(self.runtime.log_root)
        if any(
            _paths_overlap(candidate, protected)
            for candidate in target_aliases
            for protected in log_aliases
        ):
            return Decision(False, target, path, "none", size_bytes, "目標會影響刪除紀錄目錄。")

        if any(part == ".git" for part in path.parts):
            return Decision(False, target, path, "none", size_bytes, "Git 管理資料受保護。")

        if files_only_preview:
            scan_source_reason = self._files_only_scan_source_reason(path)
            if scan_source_reason:
                return Decision(False, target, path, "none", None, scan_source_reason)

        if not files_only_preview:
            cached_recent_reason = _recent_use_block(self, str(path), cached_only=True)
            if cached_recent_reason:
                return Decision(False, target, path, "none", size_bytes, cached_recent_reason)

        changed_reason = files_only_changed()
        if changed_reason:
            return Decision(False, target, path, "none", size_bytes, changed_reason)

        snapshot = self._collect_protections(None if files_only_preview else path)
        if snapshot.errors:
            return Decision(
                False,
                target,
                path,
                "none",
                size_bytes,
                "保護來源無法完整檢查：" + "; ".join(snapshot.errors),
            )

        label_match = next((label for label in snapshot.labels if target == label), None)
        if label_match:
            return Decision(
                False, target, path, "none", size_bytes, f"launchd label 受保護：{label_match}"
            )

        protected = self._protected_overlap(path, snapshot)
        if protected is not None:
            return Decision(
                False,
                target,
                path,
                "none",
                size_bytes,
                f"目標與保護項重疊：{protected.path}（來源：{protected.source}）。",
            )

        if files_only_preview:
            worktree_reason = self._files_only_worktree_reason(path)
            if worktree_reason:
                return Decision(False, target, path, "none", None, worktree_reason)

        matching_worktree = next(
            (worktree for worktree in snapshot.worktrees if _same_path(path, worktree.path)),
            None,
        )
        if matching_worktree:
            try:
                active_processes = self._processes_using_worktree(path)
            except (OSError, ValueError, subprocess.SubprocessError) as exc:
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    size_bytes,
                    f"無法安全確認執行中的程序；拒絕移除：{exc}",
                )
            if active_processes:
                process_lines: list[str] = []
                for item in active_processes:
                    if not item.elapsed:
                        return Decision(
                            False,
                            target,
                            path,
                            "none",
                            size_bytes,
                            f"無法解析 PID {item.pid} 執行時間；拒絕移除。",
                        )
                    process_lines.append(
                        f"PID {item.pid}，已執行 {item.elapsed}，關聯：{item.reason}"
                    )
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    size_bytes,
                    "工作樹有執行中的程序；拒絕移除：" + "；".join(process_lines),
                )
            if snapshot.gh_error:
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    size_bytes,
                    f"無法移除 worktree：gh pr list 失敗：{snapshot.gh_error}",
                )
            if matching_worktree.state_error:
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    size_bytes,
                    f"無法確認 worktree 狀態：{matching_worktree.state_error}",
                )
            if matching_worktree.dirty:
                return Decision(False, target, path, "none", size_bytes, "worktree 有未提交改動。")
            if matching_worktree.ignored_artifacts:
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    size_bytes,
                    f"worktree 含 "
                    f"{_ignored_artifacts_reason(matching_worktree.ignored_artifacts)}。",
                )
            if matching_worktree.unpushed:
                return Decision(
                    False, target, path, "none", size_bytes, "worktree 有未推送 commit。"
                )
            if matching_worktree.branch in snapshot.open_pr_branches:
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    size_bytes,
                    f"分支 {matching_worktree.branch} 有開啟中的 PR。",
                )
            if not files_only_preview:
                recent_reason = _recent_use_block(self, str(path))
                if recent_reason:
                    return Decision(False, target, path, "none", size_bytes, recent_reason)
            mutation_reason = _mutation_preflight_reason(path, worktree=True)
            if mutation_reason:
                return Decision(False, target, path, "none", size_bytes, mutation_reason)
            size_bytes, file_count, size_error = _measure_size_and_file_count(path)
            if size_error:
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    size_bytes,
                    f"無法安全計算目標大小：{size_error}",
                )
            return Decision(
                True,
                target,
                path,
                "worktree_remove",
                size_bytes,
                (
                    "worktree 乾淨、沒有未推送 commit、沒有開啟中的 PR；"
                    "將用一般 git worktree remove 移除。"
                ),
                file_count=file_count,
            )

        for worktree in snapshot.worktrees:
            if _paths_overlap(path, worktree.path) and (
                worktree.dirty
                or worktree.ignored_artifacts
                or worktree.unpushed
                or worktree.state_error
            ):
                reasons: list[str] = []
                if worktree.dirty:
                    reasons.append("有未提交改動")
                if worktree.ignored_artifacts:
                    reasons.append(_ignored_artifacts_reason(worktree.ignored_artifacts))
                if worktree.unpushed:
                    reasons.append("有未推送 commit")
                if worktree.state_error:
                    reasons.append("狀態未知")
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    size_bytes,
                    f"目標與受保護 worktree 重疊：{worktree.path}（{'；'.join(reasons)}）。",
                )
            if _paths_overlap(path, worktree.path) and snapshot.gh_error:
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    size_bytes,
                    f"無法確認 worktree 是否有開啟中的 PR：{snapshot.gh_error}",
                )
            if _paths_overlap(path, worktree.path) and worktree.branch in snapshot.open_pr_branches:
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    size_bytes,
                    f"目標位於開啟中的 PR 分支 worktree：{worktree.branch}。",
                )

        if not files_only_preview:
            recent_reason, unborn_errors = _recent_use_status(self, str(path))
            if recent_reason:
                return Decision(False, target, path, "none", size_bytes, recent_reason)
            if unborn_errors:
                if self._archive_proof_index is None:
                    return Decision(
                        False,
                        target,
                        path,
                        "none",
                        size_bytes,
                        "無法完整確認 worktree 近期使用狀態："
                        + "；".join(unborn_errors)
                        + "；跳過。",
                    )
                proof = used_archive_proof or self._verify_archive_proof(path)
                if not proof.verified:
                    return Decision(
                        False,
                        target,
                        path,
                        "none",
                        size_bytes,
                        "無法完整確認 worktree 近期使用狀態："
                        + "；".join(unborn_errors)
                        + f"；封存證明未通過：{proof.error}；跳過。",
                    )
                used_archive_proof = proof
                archive_relaxed.append("內含無提交 Git 程式庫（改核對 48 小時檔案修改時間）")

        if used_archive_proof is not None and not files_only_preview:
            assessment_key = str(_lexical_absolute(path))
            assessment = self.recent_use_assessments.get(assessment_key)
            if assessment is None:
                assessment = assess_recent_use(self, str(path))
                self.recent_use_assessments[assessment_key] = assessment
            if assessment.recent_48h_signal:
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    size_bytes,
                    f"48 小時內有檔案修改（{assessment.recent_48h_signal}）；封存證明不放寬。",
                )
            if assessment.recent_48h_error:
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    size_bytes,
                    f"無法完整確認 48 小時內檔案修改時間：{assessment.recent_48h_error}；跳過。",
                )
            open_reason = self._archive_proof_open_process_reason(path)
            if open_reason:
                return Decision(False, target, path, "none", size_bytes, open_reason)
            self._archive_proofs[path] = used_archive_proof

        changed_reason = files_only_changed()
        if changed_reason:
            return Decision(False, target, path, "none", size_bytes, changed_reason)

        if files_only_preview:
            try:
                final_snapshot = _files_only_target_snapshot(path)
            except (OSError, ValueError) as exc:
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    None,
                    f"純檔案預覽拒絕已變更目標：{exc}",
                )
            if final_snapshot != files_only_snapshot:
                return Decision(
                    False,
                    target,
                    path,
                    "none",
                    None,
                    "純檔案預覽期間目標型態或中繼資料改變；拒絕使用。",
                )
            size_bytes = final_snapshot.size
            return Decision(
                True,
                target,
                path,
                "trash_file",
                size_bytes,
                "保護路徑、產品引用、worktree 與待合併狀態均已檢查；目標仍是一般檔案。",
            )

        action = "trash_directory" if path.is_dir() and not path.is_symlink() else "trash_file"
        mutation_reason = _mutation_preflight_reason(path)
        if mutation_reason:
            return Decision(False, target, path, "none", size_bytes, mutation_reason)
        size_bytes, size_error = _measure_size(path)
        if size_error:
            return Decision(
                False, target, path, "none", size_bytes, f"無法安全計算目標大小：{size_error}"
            )
        released_note = (
            "同資料夾有待合併標記，但標記指向另一個檔；目標是已釋放且未修改的正式庫複本。"
            if path in self._released_clone_proofs
            else ""
        )
        proof_note = (
            f"封存證明：{used_archive_proof.proof_label}（放寬：{'、'.join(archive_relaxed)}）；"
            if used_archive_proof is not None
            else ""
        )
        return Decision(
            True,
            target,
            path,
            action,
            size_bytes,
            proof_note
            + released_note
            + (
                "保護清單、產品程式路徑、LaunchAgents、crontab 與 worktree 狀態"
                "均已檢查，沒有重疊；將移到 Trash。"
            ),
        )

    def _collect_protections(self, target: Path | None = None) -> ProtectionSnapshot:
        if self._batch_cache_enabled:
            if (
                self._batch_protections is None
                or time.monotonic() - self._batch_snapshot_at >= PROTECTION_SNAPSHOT_MAX_AGE_SECONDS
            ):
                self._reset_batch_snapshot()
                self._batch_protections = self._collect_shared_protections()
                self._batch_snapshot_at = time.monotonic()
            shared = self._batch_protections
            snapshot = ProtectionSnapshot(
                paths=shared.paths,
                labels=shared.labels,
                errors=list(shared.errors),
            )
        else:
            snapshot = self._collect_shared_protections()

        if target is not None:
            self._collect_target_protections(snapshot, target)
        return snapshot

    def _collect_shared_protections(self) -> ProtectionSnapshot:
        snapshot = ProtectionSnapshot()
        main_checkout_aliases = _path_aliases(self.runtime.main_checkout or CANONICAL_REPO)
        try:
            for raw_line in self.runtime.protected_file.read_text(encoding="utf-8").splitlines():
                value = raw_line.strip()
                if not value or value.startswith("#"):
                    continue
                if Path(value).is_absolute():
                    path = Path(value)
                    snapshot.paths.append(
                        ProtectedPath(
                            path,
                            "tools/protected_paths.txt",
                            container=_is_container_reference(path, main_checkout_aliases),
                        )
                    )
                elif _LABEL_RE.fullmatch(value):
                    snapshot.labels.add(value)
                else:
                    snapshot.errors.append(f"保護清單格式無效：{value}")
        except (OSError, UnicodeError) as exc:
            snapshot.errors.append(f"無法讀取 tools/protected_paths.txt：{exc}")

        try:
            snapshot.paths.extend(self._database_map_references(main_checkout_aliases))
        except RuntimeError as exc:
            snapshot.errors.append(f"資料庫來源映射掃描失敗：{exc}")

        for ref in (self.runtime.origin_ref, None):
            try:
                snapshot.paths.extend(self._product_references(ref))
            except RuntimeError as exc:
                source = self.runtime.origin_ref if ref else "目前工作樹"
                snapshot.errors.append(f"產品路徑掃描失敗（{source}）：{exc}")

        try:
            plist_paths, launchd_labels = self._launchd_references()
            snapshot.paths.extend(plist_paths)
            snapshot.labels.update(launchd_labels)
        except RuntimeError as exc:
            snapshot.errors.append(f"LaunchAgents 掃描失敗：{exc}")

        try:
            snapshot.paths.extend(self._crontab_references())
        except RuntimeError as exc:
            snapshot.errors.append(f"crontab 掃描失敗：{exc}")

        return snapshot

    def _collect_target_protections(self, snapshot: ProtectionSnapshot, target: Path) -> None:
        try:
            snapshot.worktrees = self._worktree_states(target)
        except RuntimeError as exc:
            snapshot.errors.append(f"worktree 狀態掃描失敗：{exc}")

        if snapshot.worktrees:
            result = self._run(
                [
                    "gh",
                    "pr",
                    "list",
                    "--state",
                    "open",
                    "--json",
                    "headRefName",
                    "--limit",
                    "1000",
                ]
            )
            if result.returncode != 0:
                snapshot.gh_error = _command_error(result)
            else:
                try:
                    rows: object = json.loads(result.stdout)
                    if not _is_object_list(rows):
                        raise ValueError("回傳不是 JSON 陣列")
                    branches: set[str] = set()
                    for row in rows:
                        if _is_string_keyed_dict(row):
                            branch = row.get("headRefName")
                            if isinstance(branch, str):
                                branches.add(branch)
                    snapshot.open_pr_branches = branches
                except (json.JSONDecodeError, ValueError) as exc:
                    snapshot.gh_error = f"回傳格式無效：{exc}"

    def _database_map_references(self, main_checkout_aliases: set[Path]) -> list[ProtectedPath]:
        main_checkout = self.runtime.main_checkout or CANONICAL_REPO
        locations_path = main_checkout / "data/databases/database-locations.json"
        try:
            locations_payload: object = json.loads(locations_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            return []
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"無法讀取 {locations_path}: {exc}") from exc
        if not _is_string_keyed_dict(locations_payload):
            raise RuntimeError(f"格式無效：{locations_path}")

        map_reference = locations_payload.get("source_to_target_map")
        if not isinstance(map_reference, str) or not map_reference:
            raise RuntimeError(f"source_to_target_map 無效：{locations_path}")
        map_path = Path(map_reference).expanduser()
        if not map_path.is_absolute():
            map_path = locations_path.parent / map_path
        try:
            map_payload: object = json.loads(map_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise RuntimeError(f"無法讀取 {map_path}: {exc}") from exc
        if not _is_string_keyed_dict(map_payload):
            raise RuntimeError(f"格式無效：{map_path}")
        mappings = map_payload.get("mappings")
        if not isinstance(mappings, list):
            raise RuntimeError(f"mappings 無效：{map_path}")

        references: list[ProtectedPath] = []

        def add_reference(value: object, *, row_number: int, field_name: str) -> None:
            if value is None:
                return
            if not isinstance(value, str) or not value:
                raise RuntimeError(f"mappings[{row_number}].{field_name} 不是路徑")
            path = Path(value).expanduser()
            if not path.is_absolute():
                path = map_path.parent / path
            references.append(
                ProtectedPath(
                    path,
                    f"database source-to-target map {map_path}",
                    container=_is_container_reference(path, main_checkout_aliases),
                )
            )

        add_reference(str(map_path), row_number=0, field_name="map_path")
        for row_number, row in enumerate(cast(list[object], mappings)):
            if not _is_string_keyed_dict(row):
                raise RuntimeError(f"mappings[{row_number}] 格式無效：{map_path}")
            for field_name in ("source", "target", "backup"):
                add_reference(row.get(field_name), row_number=row_number, field_name=field_name)
            source_identity = row.get("source_identity")
            if source_identity is not None:
                if not _is_string_keyed_dict(source_identity):
                    raise RuntimeError(
                        f"mappings[{row_number}].source_identity 格式無效：{map_path}"
                    )
                for field_name in ("path", "realpath"):
                    add_reference(
                        source_identity.get(field_name),
                        row_number=row_number,
                        field_name=f"source_identity.{field_name}",
                    )
        return references

    def _product_references(self, ref: str | None) -> list[ProtectedPath]:
        argv = ["git", "-C", str(self.runtime.repo), "grep"]
        if ref is None:
            argv.append("--no-index")
        argv.extend(["-I", "-F", "-n", "-e", "/"])
        commit_id = (
            _runtime_git_commit_id(self.runtime, ref) if ref is not None else None
        )
        if ref is not None:
            argv.append(commit_id or ref)
        argv.extend(["--", "src/lottolab", "tools"])

        source_kind = "worktree" if ref is None else "origin"
        source_name = f"src/lottolab or tools ({ref or '目前工作樹'})"
        main_checkout_aliases = _path_aliases(self.runtime.main_checkout or CANONICAL_REPO)
        main_checkout_alias_key = tuple(sorted(str(alias) for alias in main_checkout_aliases))
        home_key = str(self.runtime.home)

        if commit_id is not None and self._product_reference_cache_enabled:
            cached_commit = self._origin_product_reference_cache.get(commit_id)
            if (
                cached_commit is not None
                and cached_commit.home == home_key
                and cached_commit.main_checkout_aliases == main_checkout_alias_key
            ):
                self._origin_product_reference_cache.move_to_end(commit_id)
                self._origin_product_reference_cache_hits += 1
                return [
                    ProtectedPath(item.path, source_name, container=item.container)
                    for item in cached_commit.paths
                ]
            self._origin_product_reference_cache_misses += 1

        result = self._run_retryable_scan(
            argv,
            cwd=self.runtime.repo,
            success_codes=(0, 1),
        )
        if result.returncode not in (0, 1):
            raise RuntimeError(_command_error(result))

        stdout_bytes = result.stdout.encode("utf-8")
        stdout_sha256 = hashlib.sha256(stdout_bytes).digest()
        if commit_id is None:
            cached = self._product_reference_cache.get(source_kind)
            if (
                self._product_reference_cache_enabled
                and cached is not None
                and cached.ref == ref
                and cached.stdout_sha256 == stdout_sha256
                and cached.stdout_size == len(stdout_bytes)
                and cached.home == home_key
                and cached.main_checkout_aliases == main_checkout_alias_key
            ):
                self._product_reference_cache_hits += 1
                return list(cached.paths)

            self._product_reference_cache_misses += 1
            if cached is not None:
                self._product_reference_cache_bytes -= cached.estimated_size
                del self._product_reference_cache[source_kind]

        paths: list[ProtectedPath] = []
        for output_line in result.stdout.splitlines():
            pieces = output_line.split(":", 2)
            content = pieces[2] if len(pieces) == 3 else output_line
            for value in _paths_in_text(content, self.runtime.home):
                is_container = _is_container_reference(value, main_checkout_aliases)
                paths.append(ProtectedPath(value, source_name, container=is_container))

        if commit_id is not None and self._product_reference_cache_enabled:
            paths_tuple = tuple(paths)
            estimated_size = 128 + sum(
                _PRODUCT_REFERENCE_CACHE_BYTES_PER_PATH
                + len(str(item.path).encode("utf-8"))
                + len(item.source.encode("utf-8"))
                for item in paths_tuple
            )
            old_entry = self._origin_product_reference_cache.pop(commit_id, None)
            if old_entry is not None:
                self._origin_product_reference_cache_bytes -= old_entry.estimated_size
            if (
                estimated_size + self._origin_product_reference_cache_bytes
                <= _PRODUCT_REFERENCE_CACHE_MAX_TOTAL_BYTES
            ):
                self._origin_product_reference_cache[commit_id] = _OriginProductReferenceCacheEntry(
                    home=home_key,
                    main_checkout_aliases=main_checkout_alias_key,
                    paths=paths_tuple,
                    estimated_size=estimated_size,
                )
                self._origin_product_reference_cache_bytes += estimated_size
                while (
                    self._origin_product_reference_cache_bytes
                    > _PRODUCT_REFERENCE_CACHE_MAX_TOTAL_BYTES
                ):
                    _old_commit, old_value = self._origin_product_reference_cache.popitem(
                        last=False
                    )
                    self._origin_product_reference_cache_bytes -= old_value.estimated_size
        elif commit_id is None and self._product_reference_cache_enabled:
            paths_tuple = tuple(paths)
            estimated_size = 128 + sum(
                _PRODUCT_REFERENCE_CACHE_BYTES_PER_PATH
                + len(str(item.path).encode("utf-8"))
                + len(item.source.encode("utf-8"))
                for item in paths_tuple
            )
            if (
                estimated_size + self._product_reference_cache_bytes
                <= _PRODUCT_REFERENCE_CACHE_MAX_TOTAL_BYTES
            ):
                self._product_reference_cache[source_kind] = _ProductReferenceCacheEntry(
                    ref=ref,
                    stdout_sha256=stdout_sha256,
                    stdout_size=len(stdout_bytes),
                    home=home_key,
                    main_checkout_aliases=main_checkout_alias_key,
                    paths=paths_tuple,
                    estimated_size=estimated_size,
                )
                self._product_reference_cache_bytes += estimated_size
        return paths

    def _launchd_references(self) -> tuple[list[ProtectedPath], set[str]]:
        root = self.runtime.home / "Library/LaunchAgents"
        try:
            root_info = root.lstat()
        except FileNotFoundError:
            return [], set()
        except OSError as exc:
            raise RuntimeError(f"無法檢查 {root}: {exc}") from exc
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            raise RuntimeError(f"不是目錄：{root}")
        paths: list[ProtectedPath] = []
        labels: set[str] = set()
        try:
            files = sorted(root.glob("*.plist"))
        except OSError as exc:
            raise RuntimeError(str(exc)) from exc
        for plist_path in files:
            try:
                with plist_path.open("rb") as handle:
                    payload: object = plistlib.load(handle)
            except (OSError, plistlib.InvalidFileException, ValueError) as exc:
                raise RuntimeError(f"無法讀取 {plist_path}: {exc}") from exc
            paths.append(ProtectedPath(plist_path, f"LaunchAgent plist {plist_path}"))
            label = payload.get("Label") if _is_string_keyed_dict(payload) else None
            if isinstance(label, str):
                labels.add(label)
            for text_value in _string_values(payload):
                stripped_value = text_value.strip()
                if stripped_value.startswith(("/", "~/")):
                    paths.append(
                        ProtectedPath(
                            _path_from_reference(stripped_value, self.runtime.home),
                            f"LaunchAgent plist {plist_path}",
                        )
                    )
                for referenced in self._cached_path_references(
                    "launchd-string", text_value.encode("utf-8")
                ):
                    paths.append(ProtectedPath(referenced, f"LaunchAgent plist {plist_path}"))
        return paths, labels

    def _crontab_references(self) -> list[ProtectedPath]:
        result = self._run(["crontab", "-l"])
        if result.returncode != 0:
            if result.returncode == 1 and "no crontab" in result.stderr.lower():
                return []
            raise RuntimeError(_command_error(result))
        paths: list[ProtectedPath] = []
        for line_number, line in enumerate(result.stdout.splitlines(), start=1):
            try:
                tokens = shlex.split(line, comments=True)
            except ValueError as exc:
                raise RuntimeError(f"crontab 第 {line_number} 行無法解析：{exc}") from exc
            referenced_paths = list(
                self._cached_path_references("crontab-line", line.encode("utf-8"))
            )
            for token in tokens:
                if token.startswith(("/", "~/")):
                    referenced_paths.append(_path_from_reference(token, self.runtime.home))
                for part in token.split("=")[1:]:
                    if part.startswith(("/", "~/")):
                        referenced_paths.append(_path_from_reference(part, self.runtime.home))
            for referenced in referenced_paths:
                paths.append(ProtectedPath(referenced, f"crontab line {line_number}"))
        return paths

    def _worktree_states(self, target: Path) -> list[Worktree]:
        target_aliases = _path_aliases(target)
        main_checkout_aliases = _path_aliases(self.runtime.main_checkout or CANONICAL_REPO)
        entries = self._worktree_entries()
        worktrees: list[Worktree] = []
        for entry in entries:
            raw_path = entry.get("worktree")
            head = entry.get("HEAD", "")
            if not raw_path:
                continue
            path = Path(raw_path)
            worktree_aliases = _path_aliases(path)
            is_main_checkout = bool(worktree_aliases & main_checkout_aliases)
            target_is_inside_main_checkout = any(
                _is_ancestor_or_same(checkout_alias, target_alias)
                for checkout_alias in main_checkout_aliases
                for target_alias in target_aliases
            )
            if is_main_checkout and target_is_inside_main_checkout:
                continue
            if not any(
                _paths_overlap(target_alias, worktree_alias)
                for target_alias in target_aliases
                for worktree_alias in worktree_aliases
            ):
                continue
            if not path.exists():
                worktrees.append(
                    Worktree(
                        path,
                        head,
                        _branch_name(entry.get("branch")),
                        True,
                        True,
                        "worktree 路徑不存在",
                    )
                )
                continue
            status = self._run(
                [
                    "git",
                    "--no-optional-locks",
                    "-C",
                    str(path),
                    "status",
                    "--porcelain",
                    "--untracked-files=all",
                    "--ignored=matching",
                ],
                cwd=path,
            )
            if status.returncode != 0:
                worktrees.append(
                    Worktree(
                        path,
                        head,
                        _branch_name(entry.get("branch")),
                        True,
                        True,
                        _command_error(status),
                    )
                )
                continue
            status_lines = tuple(status.stdout.splitlines())
            dirty = any(not line.startswith("!! ") for line in status_lines)
            ignored_artifacts = tuple(
                line
                for line in status_lines
                if line.startswith("!! ") and not _is_ignored_regenerable_cache_entry(line, path)
            )
            unpushed, push_error = self._has_unpushed_commits(path)
            worktrees.append(
                Worktree(
                    path=path,
                    head=head,
                    branch=_branch_name(entry.get("branch")),
                    dirty=dirty,
                    unpushed=unpushed,
                    state_error=push_error,
                    ignored_artifacts=ignored_artifacts,
                )
            )
        return worktrees

    def _has_unpushed_commits(self, worktree: Path) -> tuple[bool, str | None]:
        upstream = self._run(
            [
                "git",
                "-C",
                str(worktree),
                "rev-parse",
                "--abbrev-ref",
                "--symbolic-full-name",
                "@{upstream}",
            ],
            cwd=worktree,
        )
        if upstream.returncode == 0 and upstream.stdout.strip():
            count = self._run(
                [
                    "git",
                    "-C",
                    str(worktree),
                    "rev-list",
                    "--count",
                    f"{upstream.stdout.strip()}..HEAD",
                ],
                cwd=worktree,
            )
            if count.returncode != 0:
                return True, _command_error(count)
            try:
                return int(count.stdout.strip()) > 0, None
            except ValueError:
                return True, "無法解析 upstream ahead commit 數量"

        remote_branches = self._run(
            ["git", "-C", str(worktree), "branch", "--remotes", "--contains", "HEAD"],
            cwd=worktree,
        )
        if remote_branches.returncode != 0:
            return True, _command_error(remote_branches)
        return not bool(remote_branches.stdout.strip()), None

    def _execute(self, decision: Decision) -> tuple[str, str]:
        if decision.path is None:
            raise OSError("missing target path")
        original_markers = self._superseded_markers.get(decision.path, ())
        original_release = self._released_clone_proofs.get(decision.path, ())
        if original_markers or original_release:
            # The target itself must be hashed again at action time. Keep the
            # batch cache for replacement files, whose metadata is rechecked.
            self._superseded_hashes.pop(decision.path, None)
            scratch_root = (self.runtime.main_checkout or CANONICAL_REPO) / ".task-data/_scratch"
            checked_markers: list[Path] = []
            checked_release: list[str] = []
            reason, error = _merge_pending_guard(
                decision.path,
                scratch_root,
                scratch_root / "merge_pending_audit/merged_verified.json",
                runtime=self.runtime, batch=self._superseded_batch,
                hash_cache=self._superseded_hashes, proof_markers=checked_markers,
                released_proof=checked_release,
            )
            if (
                reason
                or error
                or tuple(checked_markers) != original_markers
                or tuple(checked_release) != original_release
            ):
                subject = "接替證明" if original_markers else "複本例外"
                raise OSError(f"{subject}在執行前失效；已拒絕移動目標。")
        if decision.path in self._archive_proofs:
            proof_change = msa_archive_proof.verify_markers_and_size_unchanged(
                decision.path, self._archive_proofs[decision.path]
            )
            if proof_change:
                raise OSError(f"封存證明在執行前失效：{proof_change}；已拒絕移動目標。")
        if decision.action == "worktree_remove":
            timeout = _worktree_remove_timeout_seconds(decision.file_count)
            result = self._run(
                [
                    "git",
                    "-C",
                    str(self.runtime.repo),
                    "-c",
                    "core.fsmonitor=false",
                    "worktree",
                    "remove",
                    str(decision.path),
                ],
                cwd=self.runtime.repo,
                timeout=timeout,
            )
            if result.returncode == COMMAND_TIMEOUT_RETURN_CODE:
                list_result = self._run_retryable_scan(
                    [
                        "git",
                        "-C",
                        str(self.runtime.repo),
                        "worktree",
                        "list",
                        "--porcelain",
                    ],
                    cwd=self.runtime.repo,
                )
                prune_result = self._run(
                    [
                        "git",
                        "-C",
                        str(self.runtime.repo),
                        "worktree",
                        "prune",
                        "--dry-run",
                        "--verbose",
                    ],
                    cwd=self.runtime.repo,
                )
                list_status = _worktree_list_status(list_result, decision.path)
                prune_status = _worktree_prune_status(prune_result)
                raise WorktreeRemovalTimedOut(
                    f"部分移除：git worktree remove 等待 {timeout} 秒後逾時；"
                    f"git worktree list：{list_status}；"
                    f"git worktree prune --dry-run --verbose：{prune_status}。"
                    "未執行 prune，也沒有把目標移到 Trash。"
                    "建議先由 Owner 核對目標目錄和 worktree 登記，再依 dry-run 結果決定後續處理。"
                )
            if result.returncode != 0:
                raise OSError(_command_error(result))
            if os.path.lexists(decision.path):
                raise OSError("git worktree remove 回報成功，但 worktree 路徑仍存在")
            return "WORKTREE_REMOVED", f"worktree 已用 git worktree remove 移除：{decision.path}"

        self.runtime.trash.mkdir(parents=True, exist_ok=True)
        self.runtime.trash.lstat()
        if not self.runtime.trash.is_dir() or self.runtime.trash.is_symlink():
            raise OSError(f"Trash 不是安全的目錄：{self.runtime.trash}")
        destination = self.runtime.trash / f"{decision.path.name}.msa-delete-{uuid.uuid4().hex}"
        source_snapshot: tuple[FileSystemEntrySnapshot, ...] | None = None
        source_snapshot_error = ""
        try:
            try:
                source_snapshot = _capture_move_snapshot(decision.path)
            except OSError as exc:
                source_snapshot = None
                source_snapshot_error = str(exc)
            else:
                source_snapshot_error = ""
            shutil.move(str(decision.path), str(destination))
            if _path_exists_checked(decision.path) or not _path_exists_checked(destination):
                raise OSError("移動結果未通過來源不存在、Trash 目的存在的讀回檢查")
        except (OSError, shutil.Error) as exc:
            try:
                source_complete = (
                    source_snapshot is not None
                    and _capture_move_snapshot(decision.path) == source_snapshot
                )
                source_check = (
                    "來源內容、項目與中繼資料完整" if source_complete else "來源完整性不符"
                )
                if source_snapshot is None:
                    source_check = f"無法建立來源快照：{source_snapshot_error}"
            except OSError as check_exc:
                source_complete = False
                source_check = f"無法確認來源完整性：{check_exc}"
            try:
                destination_exists = _path_exists_checked(destination)
                destination_check = (
                    "Trash 沒有留下部分複本"
                    if not destination_exists
                    else "Trash 目的仍存在，可能留下部分複本"
                )
            except OSError as check_exc:
                destination_exists = True
                destination_check = f"無法確認 Trash 是否留下部分複本：{check_exc}"
            safe_to_continue = source_complete and not destination_exists
            reason = (
                f"移到 Trash 失敗：{exc}；{source_check}；{destination_check}；"
                f"來源路徑：{decision.path}；Trash 目的路徑：{destination}"
            )
            raise TrashMoveFailure(
                decision.path,
                destination,
                reason,
                safe_to_continue=safe_to_continue,
            ) from exc
        return "MOVED_TO_TRASH", f"目標已移到 Trash：{destination}"

    def _record(
        self, decision: Decision, result: str, *, extra: dict[str, str] | None = None
    ) -> int:
        record: dict[str, object] = {
            "timestamp": datetime.now(UTC).isoformat(),
            "target": decision.target,
            "result": result,
            "action": decision.action,
            "reason": decision.reason,
            "size_bytes": decision.size_bytes,
            "private_size_bytes": self.private_sizes.get(decision.target, PrivateSize(None)).bytes,
        }
        if self.main_head_advanced and self.execution_guard is not None:
            record["main_head_preview"] = self.execution_guard.main_head or ""
            record["main_head_execute"] = self.main_head_execute or ""
        if extra:
            record.update(extra)
        try:
            self.runtime.log_root.mkdir(parents=True, exist_ok=True)
            if self.runtime.log_root.is_symlink() or not self.runtime.log_root.is_dir():
                raise OSError("紀錄目錄不是一般目錄")
            log_path = self.runtime.log_root / LOG_FILE_NAME
            no_follow = getattr(os, "O_NOFOLLOW", 0)
            descriptor = os.open(
                log_path,
                os.O_CREAT | os.O_APPEND | os.O_WRONLY | no_follow,
                0o600,
            )
            with os.fdopen(descriptor, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n")
        except OSError as exc:
            print(f"紀錄失敗：{exc}", file=sys.stderr)
            return 2
        return 0 if result in {"PREVIEW_ONLY", "MOVED_TO_TRASH", "WORKTREE_REMOVED"} else 1

    def _print_decision(self, decision: Decision, output: TextIO) -> None:
        output.write(f"目標：{decision.target}\n")
        output.write(f"邏輯大小：{_format_size(decision.size_bytes)}\n")
        try:
            private = (
                measure_private_size(decision.path)
                if decision.path is not None and decision.size_bytes is not None
                else PrivateSize(None, "安全判斷未量測此目標")
            )
        except Exception as exc:
            private = PrivateSize(None, f"量測失敗：{exc}")
        self.private_sizes[decision.target] = private
        detail = f"（{private.reason}）" if private.reason else ""
        output.write(f"APFS 私有大小（刪除後至少可回收）：{_format_size(private.bytes)}{detail}\n")
        output.write(f"動作：{_action_text(decision.action)}\n")
        output.write(f"安全判斷：{'允許' if decision.allowed else '擋下'}；{decision.reason}\n")
        output.write(
            "結果：預覽，尚未改動目標\n" if decision.allowed else "結果：擋下，未改動目標\n"
        )
        output.write(f"紀錄位置：{self.runtime.log_root / LOG_FILE_NAME}\n")

    @staticmethod
    def _print_result(decision: Decision, output: TextIO) -> None:
        output.write(f"結果：{'允許' if decision.allowed else '擋下'}；{decision.reason}\n")


def _is_interactive(stream: TextIO) -> bool:
    isatty = getattr(stream, "isatty", None)
    return bool(callable(isatty) and isatty())


def _command_error(result: subprocess.CompletedProcess[str]) -> str:
    detail = (result.stderr or result.stdout or "").strip()
    return detail or f"exit code {result.returncode}"


def _worktree_list_status(result: subprocess.CompletedProcess[str], target: Path) -> str:
    if result.returncode != 0:
        return f"查詢失敗：{_command_error(result)}"
    for block in result.stdout.strip().split("\n\n"):
        lines = [line.strip() for line in block.splitlines() if line.strip()]
        if not lines or not lines[0].startswith("worktree "):
            continue
        listed_path = Path(lines[0].removeprefix("worktree "))
        if _same_path(listed_path, target):
            details = "；".join(lines[1:])
            suffix = f"（{details}）" if details else ""
            return f"仍列出目標登記{suffix}"
    return "未列出目標登記"


def _worktree_prune_status(result: subprocess.CompletedProcess[str]) -> str:
    if result.returncode != 0:
        return f"dry-run 查詢失敗：{_command_error(result)}"
    details = result.stdout.strip()
    return f"dry-run 候選：{details}" if details else "dry-run 沒有可修剪登記"


def _branch_name(value: str | None) -> str | None:
    if not value:
        return None
    return value.removeprefix("refs/heads/")


def _paths_in_text(text: str, home: Path) -> list[Path]:
    found: list[Path] = []
    for match in _QUOTED_PATH_RE.finditer(text):
        value = match.group(1).replace(r"\ ", " ")
        found.append(_path_from_reference(value, home))
    for pattern in (_ABSOLUTE_PATH_RE, _HOME_PATH_RE):
        for match in pattern.finditer(text):
            value = match.group(0).rstrip(".,;:)]}")
            if value in {"", "/", "~/"}:
                continue
            found.append(_path_from_reference(value.replace(r"\ ", " "), home))
    return found


def _path_from_reference(value: str, home: Path) -> Path:
    if value.startswith("~/"):
        return _lexical_absolute(home / value[2:])
    return _lexical_absolute(Path(value))


def _string_values(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if _is_string_keyed_dict(value):
        output: list[str] = []
        for key, nested in value.items():
            output.append(key)
            output.extend(_string_values(nested))
        return output
    if _is_object_sequence(value):
        output = []
        for nested in value:
            output.extend(_string_values(nested))
        return output
    return []


def _is_object_list(value: object) -> TypeGuard[list[object]]:
    return isinstance(value, list)


def _is_object_sequence(value: object) -> TypeGuard[list[object] | tuple[object, ...]]:
    return isinstance(value, (list, tuple))


def _is_string_keyed_dict(value: object) -> TypeGuard[dict[str, object]]:
    if not isinstance(value, dict):
        return False
    entries = cast(dict[object, object], value)
    return all(isinstance(key, str) for key in entries)


def _lexical_absolute(path: Path) -> Path:
    return Path(os.path.abspath(os.path.normpath(str(path))))


def _resolved(path: Path) -> Path:
    try:
        return path.resolve(strict=False)
    except OSError:
        return _lexical_absolute(path)


def _path_aliases(path: Path) -> set[Path]:
    return {_lexical_absolute(path), _resolved(path)}


def _same_path(left: Path, right: Path) -> bool:
    return bool(_path_aliases(left) & _path_aliases(right))


def _is_ancestor_or_same(parent: Path, child: Path) -> bool:
    return parent == child or parent in child.parents


def _paths_overlap(left: Path, right: Path) -> bool:
    return _is_ancestor_or_same(left, right) or _is_ancestor_or_same(right, left)


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _path_file_flags(path: Path, *, follow_symlinks: bool = False) -> int:
    info = path.stat() if follow_symlinks else path.lstat()
    return int(getattr(info, "st_flags", 0))


def _immutable_flags_reason(path: Path, flags: int) -> str | None:
    labels: list[str] = []
    if flags & int(getattr(stat, "UF_IMMUTABLE", 0x00000002)):
        labels.append("uchg")
    if flags & int(getattr(stat, "SF_IMMUTABLE", 0x00020000)):
        labels.append("schg")
    if not labels:
        return None
    return f"{path} 有 {'、'.join(labels)} 旗標"


def _entry_immutable_reason(path: Path) -> str | None:
    try:
        flags = _path_file_flags(path)
    except OSError as exc:
        return f"無法確認 {path} 的 uchg/schg 旗標：{exc}"
    return _immutable_flags_reason(path, flags)


def _directory_write_reason(path: Path) -> str | None:
    try:
        info = path.stat()
    except OSError as exc:
        return f"無法確認資料夾寫入權限 {path}：{exc}"
    if not stat.S_ISDIR(info.st_mode):
        return f"路徑不是一般資料夾，無法確認寫入權限：{path}"
    write_bits = stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH
    if not info.st_mode & write_bits:
        return f"資料夾沒有寫入權限：{path}"
    execute_bits = stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH
    if not info.st_mode & execute_bits:
        return f"資料夾沒有搜尋／執行權限：{path}"
    if not os.access(path, os.W_OK | os.X_OK):
        return f"目前使用者對資料夾沒有寫入權限：{path}"
    immutable = _immutable_flags_reason(
        path,
        int(getattr(info, "st_flags", 0)),
    )
    return immutable


def _mutation_preflight_reason(path: Path, *, worktree: bool = False) -> str | None:
    """Reject targets whose move/removal cannot safely write through directories."""
    parent = path.parent
    parent_immutable = _entry_immutable_reason(parent)
    if parent_immutable:
        return f"父資料夾有不可變旗標；拒絕執行：{parent_immutable}"
    parent_write_error = _directory_write_reason(parent)
    if parent_write_error:
        return f"父資料夾不可寫；拒絕執行：{parent_write_error}"

    try:
        info = path.lstat()
    except OSError as exc:
        return f"無法確認目標寫入條件：{path}：{exc}"
    try:
        target_flags = _path_file_flags(path)
    except OSError as exc:
        return f"無法確認目標 uchg/schg 旗標：{path}：{exc}"
    target_immutable = _immutable_flags_reason(path, target_flags)
    if target_immutable:
        return f"目標有不可變旗標；拒絕執行：{target_immutable}"

    is_directory = stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
    if not is_directory:
        return None

    root_write_error = _directory_write_reason(path)
    if root_write_error:
        return f"目標資料夾不可寫；拒絕執行：{root_write_error}"
    if not worktree:
        return None

    pending = [path]
    while pending:
        directory = pending.pop()
        try:
            with os.scandir(directory) as entries:
                children = sorted(entries, key=lambda entry: entry.name)
        except OSError as exc:
            return f"無法完整檢查 worktree 資料夾寫入權限：{directory}：{exc}"
        for entry in children:
            child = Path(entry.path)
            try:
                child_info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                return f"無法確認 worktree 項目旗標：{child}：{exc}"
            child_immutable = _immutable_flags_reason(
                child,
                int(getattr(child_info, "st_flags", 0)),
            )
            if child_immutable:
                return f"worktree 項目有不可變旗標；拒絕移除：{child_immutable}"
            if stat.S_ISDIR(child_info.st_mode) and not stat.S_ISLNK(child_info.st_mode):
                child_write_error = _directory_write_reason(child)
                if child_write_error:
                    return f"worktree 含不可寫資料夾；拒絕移除：{child_write_error}"
                pending.append(child)
    return None


def _stat_snapshot_fields(info: os.stat_result) -> tuple[int, int, int, int, int, int, int]:
    return (
        int(info.st_dev),
        int(info.st_ino),
        int(info.st_mode),
        int(info.st_nlink),
        int(info.st_size),
        int(info.st_mtime_ns),
        int(info.st_ctime_ns),
    )


def _sha256_regular_file(path: Path, expected: os.stat_result) -> str:
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, os.O_RDONLY | no_follow)
    digest = hashlib.sha256()
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode) or _stat_snapshot_fields(
            before
        ) != _stat_snapshot_fields(expected):
            raise OSError(f"來源檔案在完整性檢查期間改變：{path}")
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        after = os.fstat(stream.fileno())
        if _stat_snapshot_fields(after) != _stat_snapshot_fields(before):
            raise OSError(f"來源檔案在完整性檢查期間改變：{path}")
    return digest.hexdigest()


def _capture_move_snapshot(path: Path) -> tuple[FileSystemEntrySnapshot, ...]:
    entries: list[FileSystemEntrySnapshot] = []
    pending: list[tuple[Path, str]] = [(path, ".")]
    while pending:
        current, relative = pending.pop()
        info = current.lstat()
        mode = int(info.st_mode)
        flags = int(getattr(info, "st_flags", 0))
        common = _stat_snapshot_fields(info)
        if stat.S_ISDIR(mode) and not stat.S_ISLNK(mode):
            kind = "directory"
            entries.append(
                FileSystemEntrySnapshot(
                    relative,
                    common[0],
                    common[1],
                    common[2],
                    common[3],
                    common[4],
                    common[5],
                    common[6],
                    flags,
                    kind,
                )
            )
            with os.scandir(current) as scanned:
                children = sorted(scanned, key=lambda entry: entry.name, reverse=True)
            pending.extend(
                (Path(child.path), f"{relative}/{child.name}") for child in children
            )
            continue
        if stat.S_ISREG(mode):
            kind = "file"
            digest = _sha256_regular_file(current, info)
            link_target = None
        elif stat.S_ISLNK(mode):
            kind = "symlink"
            digest = None
            link_target = os.readlink(current)
        else:
            kind = "special"
            digest = None
            link_target = None
        entries.append(
            FileSystemEntrySnapshot(
                relative,
                common[0],
                common[1],
                common[2],
                common[3],
                common[4],
                common[5],
                common[6],
                flags,
                kind,
                content_sha256=digest,
                link_target=link_target,
            )
        )
    return tuple(sorted(entries, key=lambda entry: entry.relative_path))


def _path_exists_checked(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _find_merge_pending_markers(
    target: Path,
    scratch_root: Path,
    *,
    stop_after_first: bool,
) -> tuple[list[Path], str | None]:
    markers: set[Path] = set()
    errors: list[str] = []
    candidates = sorted({_lexical_absolute(target), _resolved(target)}, key=str)

    def add_marker(marker: Path) -> bool:
        if marker.is_file():
            markers.add(_lexical_absolute(marker))
            return stop_after_first
        return False

    for candidate in candidates:
        if candidate.name == _MERGE_PENDING_NAME and add_marker(candidate):
            return sorted(markers, key=str), None

        if candidate.is_dir() and not candidate.is_symlink():

            def on_walk_error(exc: OSError) -> None:
                errors.append(f"{exc.filename or target}: {exc.strerror or exc}")

            for root, directories, files in os.walk(
                candidate, topdown=True, onerror=on_walk_error, followlinks=False
            ):
                directories[:] = sorted(
                    name for name in directories if not (Path(root) / name).is_symlink()
                )
                if _MERGE_PENDING_NAME in files:
                    marker = Path(root) / _MERGE_PENDING_NAME
                    add_marker(marker)
                    if stop_after_first:
                        return sorted(markers, key=str), None

        scratch = _resolved(scratch_root)
        if _is_ancestor_or_same(scratch, candidate):
            current = candidate if candidate.is_dir() else candidate.parent
            while _is_ancestor_or_same(scratch, current):
                marker = current / _MERGE_PENDING_NAME
                if add_marker(marker) and stop_after_first:
                    return sorted(markers, key=str), None
                if current == scratch:
                    break
                current = current.parent

    error = "；".join(errors) if errors else None
    return sorted(markers, key=str), error


def _load_merge_pending_stage(
    marker: Path,
    *,
    hash_file: Callable[[Path], str] | None = None,
) -> tuple[Path | None, str | None, str | None]:
    try:
        raw = json.loads(
            marker.read_text(encoding="utf-8"),
            parse_constant=lambda value: (_ for _ in ()).throw(
                ValueError(f"非標準 JSON 常數：{value}")
            ),
        )
        payload = json.loads(json.dumps(raw))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return None, None, str(exc)
    if not _is_string_keyed_dict(payload):
        return None, None, "marker 頂層必須是 JSON 物件。"
    stage_db = payload.get("db_path")
    stage_sha256 = payload.get("db_sha256")
    if (
        not isinstance(stage_db, str)
        or not Path(stage_db).is_absolute()
        or not isinstance(stage_sha256, str)
        or not _SHA256_RE.fullmatch(stage_sha256)
    ):
        return None, None, "marker 缺少有效的 db_path 或 db_sha256。"
    stage_path = Path(stage_db)
    if stage_path.is_symlink() or not stage_path.is_file():
        return None, None, "marker 指向的 stage DB 不存在或不是一般檔案。"
    try:
        if (hash_file or _sha256_file)(stage_path) != stage_sha256:
            return None, None, "marker 的 stage SHA-256 與目前檔案不符。"
    except OSError as exc:
        return None, None, f"無法讀取 marker 指向的 stage DB：{exc}"
    return stage_path, stage_sha256, None


def _load_changelog_stage_hashes(
    changelog_path: Path,
) -> tuple[set[str] | None, str | None]:
    if not changelog_path.exists():
        return set(), None
    hashes: set[str] = set()
    try:
        with changelog_path.open("r", encoding="utf-8") as stream:
            for line_number, line in enumerate(stream, 1):
                if not line.strip():
                    continue
                raw = json.loads(
                    line,
                    parse_constant=lambda value: (_ for _ in ()).throw(
                        ValueError(f"非標準 JSON 常數：{value}")
                    ),
                )
                payload = json.loads(json.dumps(raw))
                if not _is_string_keyed_dict(payload):
                    return None, f"第 {line_number} 行不是 JSON 物件。"
                stage_sha256 = payload.get("stage_sha256")
                if isinstance(stage_sha256, str) and _SHA256_RE.fullmatch(stage_sha256):
                    hashes.add(stage_sha256)
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return None, str(exc)
    return hashes, None


def _load_merged_verified_entries(
    audit_path: Path,
) -> tuple[list[dict[str, object]] | None, str | None]:
    try:
        raw = json.loads(
            audit_path.read_text(encoding="utf-8"),
            parse_constant=lambda value: (_ for _ in ()).throw(
                ValueError(f"非標準 JSON 常數：{value}")
            ),
        )
        payload = json.loads(json.dumps(raw))
    except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError) as exc:
        return None, str(exc)

    if not _is_string_keyed_dict(payload):
        return None, "頂層必須是 JSON 物件。"
    required_top_level = {
        "format_version",
        "formal_db",
        "formal_db_sha256",
        "generated_at",
        "entries",
    }
    if not required_top_level.issubset(payload):
        return None, "缺少必要欄位。"
    if type(payload["format_version"]) is not int or payload["format_version"] != 1:
        return None, "format_version 必須是 1。"
    formal_db = payload["formal_db"]
    formal_db_sha256 = payload["formal_db_sha256"]
    generated_at = payload["generated_at"]
    raw_entries = payload["entries"]
    if (
        not isinstance(formal_db, str)
        or not Path(formal_db).is_absolute()
        or not isinstance(formal_db_sha256, str)
        or not _SHA256_RE.fullmatch(formal_db_sha256)
        or not isinstance(generated_at, str)
        or not isinstance(raw_entries, list)
    ):
        return None, "頂層欄位格式無效。"
    try:
        generated_at_value = datetime.fromisoformat(generated_at.replace("Z", "+00:00"))
    except ValueError:
        return None, "generated_at 不是 ISO 時間。"
    if generated_at_value.tzinfo is None:
        return None, "generated_at 必須包含時區。"
    formal_db_path = Path(formal_db)
    if formal_db_path.is_symlink() or not formal_db_path.is_file():
        return None, "merged_verified.json 指向的正式庫不存在或不是一般檔案。"
    try:
        formal_stat = formal_db_path.stat()
        generated_at_ns = int(generated_at_value.timestamp() * 1_000_000_000)
        if formal_stat.st_mtime_ns > generated_at_ns:
            return None, "正式庫在 merged_verified.json 產生後有更新。"
        if _sha256_file(formal_db_path) != formal_db_sha256:
            return None, "正式庫 SHA-256 與 merged_verified.json 不符。"
    except OSError as exc:
        return None, f"無法核對 merged_verified.json 的正式庫：{exc}"

    required_entry_fields = {
        "merge_pending_json",
        "stage_db",
        "stage_db_sha256",
        "stage_cells",
        "cells_found_in_formal",
        "all_cells_in_formal",
    }
    entries: list[dict[str, object]] = []
    for raw_entry in cast(list[object], raw_entries):
        if not _is_string_keyed_dict(raw_entry):
            return None, "entry 必須是 JSON 物件。"
        if not required_entry_fields.issubset(raw_entry):
            return None, "entry 缺少必要欄位。"
        merge_pending_json = raw_entry["merge_pending_json"]
        stage_db = raw_entry["stage_db"]
        stage_db_sha256 = raw_entry["stage_db_sha256"]
        stage_cells = raw_entry["stage_cells"]
        cells_found_in_formal = raw_entry["cells_found_in_formal"]
        all_cells_in_formal = raw_entry["all_cells_in_formal"]
        if (
            not isinstance(merge_pending_json, str)
            or not Path(merge_pending_json).is_absolute()
            or not isinstance(stage_db, str)
            or not Path(stage_db).is_absolute()
            or not isinstance(stage_db_sha256, str)
            or not _SHA256_RE.fullmatch(stage_db_sha256)
            or type(stage_cells) is not int
            or type(cells_found_in_formal) is not int
            or not isinstance(all_cells_in_formal, bool)
        ):
            return None, "entry 欄位格式無效。"
        entries.append(raw_entry)
    return entries, None


def _merge_pending_entry_matches(
    marker: Path,
    stage_db: Path,
    stage_sha256: str,
    entry: dict[str, object],
) -> bool:
    if entry["merge_pending_json"] != str(marker):
        return False
    if entry["stage_db"] != str(stage_db):
        return False
    if entry["stage_db_sha256"] != stage_sha256:
        return False
    if entry["all_cells_in_formal"] is not True:
        return False
    stage_cells = cast(int, entry["stage_cells"])
    cells_found_in_formal = cast(int, entry["cells_found_in_formal"])
    return stage_cells > 0 and stage_cells == cells_found_in_formal


def _merge_pending_guard(
    target: Path,
    scratch_root: Path,
    audit_path: Path,
    *,
    runtime: Runtime | None = None,
    files_only_preview: bool = False,
    batch: list[Path] | None = None,
    hash_cache: dict[Path, tuple[tuple[int, ...], str]] | None = None,
    proof_markers: list[Path] | None = None,
    released_proof: list[str] | None = None,
) -> tuple[str | None, str | None]:
    if files_only_preview:
        return _merge_pending_guard_for_file(target, scratch_root, audit_path, runtime)

    pytest_temp_candidate = target.name.startswith("msa-pytest")
    markers, scan_error = _find_merge_pending_markers(
        target,
        scratch_root,
        stop_after_first=False,
    )
    if not markers:
        return (None, scan_error)
    if pytest_temp_candidate and runtime is not None:
        exception_error = _pytest_temp_merge_pending_exception_error(
            target,
            scratch_root,
            markers,
            scan_error,
            runtime,
        )
        if exception_error is None:
            return None, None
        return (
            f"含待合併暫存庫：{markers[0]}；msa-pytest 暫存資料夾例外條件不符：{exception_error}",
            None,
        )

    def cached_marker_hash(p: Path) -> str:
        snapshot = msa_stage_superseded._snapshot(p)  # pyright: ignore[reportPrivateUsage]
        cached = hash_cache.get(p) if hash_cache is not None else None
        if cached is not None and cached[0] == snapshot:
            return cached[1]
        digest = _sha256_file(p)
        if snapshot != msa_stage_superseded._snapshot(p):  # pyright: ignore[reportPrivateUsage]
            raise OSError("stage changed while hashing")
        if hash_cache is not None:
            hash_cache[p] = (snapshot, digest)
        return digest

    stage_records: dict[Path, tuple[Path, str]] = {}
    use_marker_cache = hash_cache is not None and (
        audit_path.parent / "superseded_verified.json"
    ).is_file()
    for marker in markers:
        stage_db, stage_sha256, marker_error = _load_merge_pending_stage(
            marker, hash_file=cached_marker_hash if use_marker_cache else None
        )
        if marker_error or stage_db is None or stage_sha256 is None:
            return f"含待合併暫存庫：{marker}", None
        stage_records[marker] = (stage_db, stage_sha256)

    main_checkout = (
        runtime.main_checkout if runtime and runtime.main_checkout else scratch_root.parent.parent
    )
    changelog_path = main_checkout / "data" / "databases" / "MERGE_CHANGELOG.jsonl"
    changelog_hashes, _ = _load_changelog_stage_hashes(changelog_path)
    usable_changelog_hashes = changelog_hashes or set()
    unmatched_markers = [
        marker
        for marker, (_stage_db, stage_sha256) in stage_records.items()
        if stage_sha256 not in usable_changelog_hashes
    ]
    if unmatched_markers:
        entries: list[dict[str, object]] | None = None
        if audit_path.is_file():
            entries, _ = _load_merged_verified_entries(audit_path)
        release_candidate = released_proof is not None and _has_clone_holder(target)
        blocking: list[Path] = []
        for marker in unmatched_markers:
            stage_db, stage_sha256 = stage_records[marker]
            if entries is not None and any(
                _merge_pending_entry_matches(marker, stage_db, stage_sha256, entry)
                for entry in entries
            ):
                continue
            def cached_hash(p: Path) -> str:
                snapshot = msa_stage_superseded._snapshot(p)  # pyright: ignore[reportPrivateUsage]
                sidecars = msa_stage_superseded._sidecars(p)  # pyright: ignore[reportPrivateUsage]
                if any(sidecar is not None and sidecar[2] > 0 for sidecar in sidecars):
                    raise ValueError("SQLite sidecar exists")
                cached = hash_cache.get(p) if hash_cache is not None else None
                if cached is not None and cached[0] == snapshot:
                    return cached[1]
                digest = msa_stage_superseded.file_hash(p)
                if hash_cache is not None:
                    hash_cache[p] = (snapshot, digest)
                return digest

            if msa_stage_superseded.approved(
                target, marker, stage_db, stage_sha256,
                audit_path.parent / "superseded_verified.json",
                main_checkout / "data/databases/replay-backfill.sqlite3",
                batch or [target], cached_hash,
            ):
                if proof_markers is not None:
                    proof_markers.append(marker)
                continue
            blocking.append(marker)
            if not release_candidate:
                break
        if blocking:
            blocked = f"含待合併暫存庫：{blocking[0]}"
            if released_proof is None or not release_candidate or scan_error:
                return blocked, None
            issue = _released_clone_exception(
                target,
                {marker: stage_records[marker][0] for marker in blocking},
                scratch_root,
                main_checkout,
                runtime.log_root if runtime else scratch_root,
                released_proof,
            )
            if issue:
                return f"{blocked}；已釋放複本例外不符：{issue}", None
    return None, scan_error


def _has_clone_holder(target: Path) -> bool:
    return _is_plain_file(target) and os.path.lexists(f"{target}{_HOLDER_JSON_SUFFIX}")


def _released_clone_exception(
    target: Path,
    marker_stages: dict[Path, Path],
    scratch_root: Path,
    main_checkout: Path,
    log_root: Path,
    proof: list[str],
) -> str | None:
    """Why pending markers above target still block it; None fills proof."""
    try:
        info = target.lstat()
        evidence = [
            f"{info.st_dev}:{info.st_ino}:{info.st_size}:{info.st_mtime_ns}:{info.st_ctime_ns}"
        ]
        for marker, stage_db in sorted(marker_stages.items()):
            content = marker.read_bytes()
            payload = json.loads(content)
            if not _is_string_keyed_dict(payload) or payload.get("db_path") != str(stage_db):
                return f"待合併標記在檢查期間改變：{marker}"
            stage_info = stage_db.stat()
            if (stage_info.st_dev, stage_info.st_ino) == (info.st_dev, info.st_ino) or (
                _same_path(stage_db, target)
            ):
                return f"待合併標記指向目標本身：{marker}"
            evidence.append(f"{marker}:{hashlib.sha256(content).hexdigest()}")
        log_root.mkdir(parents=True, exist_ok=True)
        issue = msa_scratch_clone_guard.released_clone_issue(
            target,
            source_db=main_checkout / "data/databases/replay-backfill.sqlite3",
            run_guard_root=scratch_root,
            space_lease_root=scratch_root / "space-leases",
            lsof_output_dir=log_root,
        )
    except Exception as exc:
        return f"無法完成檢查：{type(exc).__name__}: {exc}"
    if issue:
        return issue
    proof.extend(evidence)
    return None


def _merge_pending_guard_for_file(
    target: Path,
    scratch_root: Path,
    audit_path: Path,
    runtime: Runtime | None,
) -> tuple[str | None, str | None]:
    """Check marker ancestors for one regular file without walking directories."""
    try:
        _files_only_target_snapshot(target)
    except (OSError, ValueError) as exc:
        return None, f"無法確認純檔案目標：{exc}"

    markers: list[Path] = []
    if target.name == _MERGE_PENDING_NAME:
        markers.append(target)

    scratch = _resolved(scratch_root)
    candidate = _lexical_absolute(target)
    if _is_ancestor_or_same(scratch, candidate):
        current = candidate.parent
        while _is_ancestor_or_same(scratch, current):
            marker = current / _MERGE_PENDING_NAME
            try:
                marker_info = marker.lstat()
            except FileNotFoundError:
                marker_info = None
            except OSError as exc:
                return None, f"無法檢查待合併標記 {marker}：{exc}"
            if marker_info is not None:
                if not stat.S_ISREG(marker_info.st_mode):
                    return None, f"待合併標記不是一般檔案：{marker}"
                markers.append(marker)
            if current == scratch:
                break
            current = current.parent

    del audit_path, runtime  # Never open an audit file in files-only mode.
    if not markers:
        return None, None
    return f"含待合併暫存庫：{markers[0]}", None


def _pytest_temp_merge_pending_exception_error(
    target: Path,
    scratch_root: Path,
    markers: list[Path],
    scan_error: str | None,
    runtime: Runtime,
) -> str | None:
    if target.is_symlink() or not target.is_dir():
        return "目標不是一般資料夾。"

    runner = runtime.command_runner or _default_command_runner
    temp_result = runner(["getconf", "DARWIN_USER_TEMP_DIR"], cwd=runtime.repo, timeout=30)
    temp_values = temp_result.stdout.strip().splitlines()
    if temp_result.returncode != 0 or temp_result.stderr.strip() or len(temp_values) != 1:
        detail = temp_result.stderr.strip() or "getconf 沒有回傳單一暫存根目錄。"
        return f"無法讀取 DARWIN_USER_TEMP_DIR：{detail}"

    temp_root = Path(temp_values[0])
    if not temp_root.is_absolute():
        return "DARWIN_USER_TEMP_DIR 不是絕對路徑。"
    try:
        temp_root_real = temp_root.resolve(strict=True)
        target_real = target.resolve(strict=True)
    except OSError as exc:
        return f"無法取得系統暫存根目錄或目標的 realpath：{exc}"
    if not temp_root_real.is_dir():
        return "DARWIN_USER_TEMP_DIR realpath 不是資料夾。"
    if target_real.parent != temp_root_real:
        return "目標 realpath 不是 DARWIN_USER_TEMP_DIR 的直接子資料夾。"
    if _MSA_PYTEST_TEMP_NAME_RE.fullmatch(target_real.name) is None:
        return "資料夾名稱不符合 ^msa-pytest\\.[A-Za-z0-9]{6}$。"

    lsof = shutil.which("lsof")
    if lsof is None:
        return "找不到 lsof，無法確認資料夾內沒有開啟中的檔案。"
    lsof_result = runner([lsof, "-nP", "+D", str(target_real)], cwd=runtime.repo, timeout=60)
    if lsof_result.stdout.strip():
        return "lsof 發現資料夾內有開啟中的檔案。"
    if lsof_result.returncode not in {0, 1} or lsof_result.stderr.strip():
        detail = lsof_result.stderr.strip() or f"lsof 結束碼為 {lsof_result.returncode}。"
        return f"lsof 無法完整檢查資料夾：{detail}"

    if scan_error:
        return f"無法完整掃描 MERGE_PENDING.json：{scan_error}"
    if not markers:
        return "掃描期間待合併標記消失，無法核對目錄內容。"
    for marker in markers:
        try:
            marker_real = marker.resolve(strict=True)
            relative_marker = marker_real.relative_to(target_real)
        except (OSError, ValueError) as exc:
            return f"待合併標記不在目標資料夾內或無法解析：{marker}（{exc}）"
        if marker_real.name != _MERGE_PENDING_NAME:
            return f"待合併標記名稱不符：{marker}"
        if not any(part.startswith("test_") for part in relative_marker.parts[:-1]):
            return f"待合併標記不在 test_ 子資料夾內：{marker}"
    return None


def _is_container_reference(path: Path, main_checkout_aliases: set[Path]) -> bool:
    if path.name in {".task-data", ".worktrees"}:
        return True
    external_worktree_container_aliases = {
        alias
        for checkout_alias in main_checkout_aliases
        for alias in _path_aliases(checkout_alias.parent / ".worktrees" / checkout_alias.name)
    }
    if _path_aliases(path) & external_worktree_container_aliases:
        return True
    # Tools name the scratch root only as the place their outputs go, so a
    # reference to it protects the root itself, not every task folder below it.
    scratch_root_aliases = {
        alias
        for checkout_alias in main_checkout_aliases
        for alias in _path_aliases(checkout_alias / ".task-data" / "_scratch")
    }
    if _path_aliases(path) & scratch_root_aliases:
        return True
    return any(
        _is_ancestor_or_same(path_alias, checkout_alias)
        for path_alias in _path_aliases(path)
        for checkout_alias in main_checkout_aliases
    )


def _trash_write_preflight(trash: Path) -> str | None:
    created_directory = False
    descriptor: int | None = None
    probe_path: Path | None = None
    error: str | None = None
    try:
        try:
            info = trash.lstat()
        except FileNotFoundError:
            trash.mkdir()
            created_directory = True
            info = trash.lstat()
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            raise OSError("Trash 不是一般目錄。")
        descriptor, raw_probe_path = tempfile.mkstemp(prefix=".msa-delete-preflight-", dir=trash)
        probe_path = Path(raw_probe_path)
        os.close(descriptor)
        descriptor = None
        probe_path.unlink()
        probe_path = None
    except OSError as exc:
        error = (
            "Trash 寫入預檢失敗（終端機權限問題）：目前終端機無法在 "
            f"{trash} 建立並刪除測試檔；請改用 macOS「終端機」App 再執行。"
            f"原因：{exc}"
        )
    finally:
        if descriptor is not None:
            try:
                os.close(descriptor)
            except OSError as exc:
                error = error or f"Trash 預檢測試檔關閉失敗：{exc}"
        if probe_path is not None and os.path.lexists(probe_path):
            try:
                probe_path.unlink()
            except OSError as exc:
                error = error or f"Trash 預檢測試檔清理失敗：{exc}"
        if created_directory:
            try:
                trash.rmdir()
            except OSError as exc:
                error = error or f"Trash 預檢目錄清理失敗：{exc}"
    return error


def _measure_size_and_file_count(
    path: Path,
) -> tuple[int | None, int | None, str | None]:
    try:
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or path.is_symlink():
            return info.st_size, 1, None
        total = 0
        file_count = 0
        pending = [path]
        while pending:
            directory = pending.pop()
            with os.scandir(directory) as entries:
                for entry in entries:
                    entry_info = entry.stat(follow_symlinks=False)
                    if entry.is_dir(follow_symlinks=False):
                        pending.append(Path(entry.path))
                    else:
                        total += entry_info.st_size
                        file_count += 1
        return total, file_count, None
    except OSError as exc:
        return None, None, str(exc)


def _measure_size(path: Path) -> tuple[int | None, str | None]:
    size_bytes, _file_count, error = _measure_size_and_file_count(path)
    return size_bytes, error


def _worktree_remove_timeout_seconds(file_count: int | None) -> int:
    count = max(file_count or 0, 0)
    return min(
        WORKTREE_REMOVE_MAX_TIMEOUT_SECONDS,
        WORKTREE_REMOVE_BASE_TIMEOUT_SECONDS + count * WORKTREE_REMOVE_SECONDS_PER_FILE,
    )


def measure_private_size(path: Path) -> PrivateSize:
    """Measure distinct non-symlink inodes; an incomplete scan is unknown."""
    if sys.platform != "darwin":
        return PrivateSize(None, "僅支援 macOS APFS")
    files: dict[tuple[int, int], int] = {}
    devices: set[int] = set()
    pending = [path]
    try:
        while pending:
            current = pending.pop()
            info = current.lstat()
            if info.st_dev not in devices:
                volume_target = current.parent if stat.S_ISLNK(info.st_mode) else current
                volume = (
                    subprocess.run(
                        ["df", "-k", str(volume_target)],
                        capture_output=True,
                        text=True,
                        check=True,
                        timeout=30,
                    )
                    .stdout.splitlines()[-1]
                    .split()[0]
                )
                result = subprocess.run(
                    ["diskutil", "info", "-plist", volume],
                    capture_output=True,
                    check=True,
                    timeout=30,
                )
                details = plistlib.loads(result.stdout)
                filesystem = str(details.get("FilesystemType", "")).casefold()
                if filesystem != "apfs":
                    return PrivateSize(None, f"檔案系統不是 APFS：{filesystem or '未知'}")
                devices.add(info.st_dev)
            if stat.S_ISLNK(info.st_mode):
                continue
            if stat.S_ISDIR(info.st_mode):
                with os.scandir(current) as entries:
                    pending.extend(Path(entry.path) for entry in entries)
            else:
                inode = (info.st_dev, info.st_ino)
                if inode not in files:
                    files[inode] = private_size_for_path(current)
    except (OSError, ValueError, IndexError, subprocess.SubprocessError) as exc:
        return PrivateSize(None, str(exc))
    return PrivateSize(files)


def _format_size(size: int | None) -> str:
    if size is None:
        return "未知"
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    value = float(size)
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{size} B"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def _action_text(action: str) -> str:
    return {
        "none": "不執行",
        "trash_file": "移到 Trash",
        "trash_directory": "整個資料夾移到 Trash",
        "worktree_remove": "git worktree remove（不使用 --force）",
    }.get(action, action)


def _snapshot_target_list(path: Path) -> tuple[TargetListSnapshot, bytes]:
    before = path.lstat()
    if not stat.S_ISREG(before.st_mode):
        raise ValueError("清單必須是一般檔案，不能是 symlink 或特殊檔案。")
    contents = path.read_bytes()
    after = path.lstat()
    if (
        before.st_ino != after.st_ino
        or before.st_size != after.st_size
        or before.st_mtime_ns != after.st_mtime_ns
    ):
        raise ValueError("讀取期間清單檔案有變動；拒絕使用。")
    snapshot = TargetListSnapshot(
        mtime_ns=after.st_mtime_ns,
        size=after.st_size,
        inode=after.st_ino,
        sha256=hashlib.sha256(contents).hexdigest(),
    )
    return snapshot, contents


def _lstat_without_symlink_components(path: Path) -> os.stat_result:
    if not path.is_absolute():
        raise ValueError(f"路徑必須是絕對路徑：{path}")
    current = Path(path.anchor)
    parts = path.parts[1:]
    info = current.lstat()
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(f"路徑元件是符號連結：{current}")
    for index, part in enumerate(parts):
        current = current / part
        info = current.lstat()
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"路徑元件是符號連結：{current}")
        if index < len(parts) - 1 and not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"路徑中間元件不是一般目錄：{current}")
    return info


def _files_only_target_snapshot(path: Path) -> FilesOnlyTargetSnapshot:
    info = _lstat_without_symlink_components(path)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(f"目標不是一般檔案：{path}")
    if info.st_nlink != 1:
        raise ValueError(f"目標有硬連結，別名狀態不明：{path}")
    return FilesOnlyTargetSnapshot(
        device=info.st_dev,
        inode=info.st_ino,
        mode=info.st_mode,
        links=info.st_nlink,
        size=info.st_size,
        mtime_ns=info.st_mtime_ns,
        ctime_ns=info.st_ctime_ns,
    )


def _files_only_list_path(path: Path, runtime: Runtime) -> tuple[Path, os.stat_result]:
    raw_path = os.fspath(path)
    if not path.is_absolute():
        raise ValueError("純檔案預覽的清單必須使用絕對路徑。")
    if "\x00" in raw_path or any(part == ".." for part in raw_path.split(os.sep)):
        raise ValueError("清單路徑含有非法元件。")

    checkout = runtime.main_checkout or runtime.repo
    scratch_root = checkout / ".task-data" / "_scratch"
    scratch_info = _lstat_without_symlink_components(scratch_root)
    if not stat.S_ISDIR(scratch_info.st_mode):
        raise ValueError("專案 _scratch 不是一般目錄。")

    try:
        path.relative_to(scratch_root)
    except ValueError as exc:
        raise ValueError("清單必須位於專案 _scratch 內。") from exc
    if path == scratch_root:
        raise ValueError("_scratch 目錄本身不能當清單。")

    info = _lstat_without_symlink_components(path)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("清單必須是一般檔案，不能是目錄、符號連結或特殊檔案。")
    if info.st_nlink != 1:
        raise ValueError("清單有硬連結；拒絕使用別名不明的檔案。")

    manager = DeleteManager(runtime)
    scan_source_reason = manager._files_only_scan_source_reason(  # pyright: ignore[reportPrivateUsage]
        path
    )
    if scan_source_reason:
        raise ValueError(f"清單路徑受保護：{scan_source_reason}")
    list_aliases = _path_aliases(path)
    for item in (
        ProtectedPath(runtime.protected_file, "tools/protected_paths.txt"),
        ProtectedPath(runtime.log_root, "刪除紀錄目錄"),
    ):
        item_aliases = _path_aliases(item.path)
        overlaps = any(
            _paths_overlap(candidate, protected_alias)
            for candidate in list_aliases
            for protected_alias in item_aliases
        )
        if overlaps:
            raise ValueError(f"清單路徑受保護：{item.path}（來源：{item.source}）。")

    merge_reason, merge_error = _merge_pending_guard(
        path,
        scratch_root,
        scratch_root / "merge_pending_audit" / "merged_verified.json",
        runtime=runtime,
        files_only_preview=True,
    )
    if merge_reason:
        raise ValueError(f"清單位於待合併目錄：{merge_reason}")
    if merge_error:
        raise ValueError(f"無法檢查清單待合併標記：{merge_error}")
    return path, info


def _read_files_only_target_list(
    path: Path, runtime: Runtime, manager: DeleteManager | None = None
) -> tuple[list[str], TargetListSnapshot, dict[str, FilesOnlyTargetSnapshot]]:
    path, path_info = _files_only_list_path(path, runtime)
    no_follow = getattr(os, "O_NOFOLLOW", None)
    if no_follow is None:
        raise ValueError("此平台不支援安全開啟清單的 O_NOFOLLOW。")
    flags = os.O_RDONLY | no_follow | getattr(os, "O_CLOEXEC", 0)
    flags |= getattr(os, "O_NONBLOCK", 0)
    descriptor = os.open(path, flags)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError("清單開啟後型態或硬連結狀態改變。")
        if (before.st_dev, before.st_ino) != (path_info.st_dev, path_info.st_ino):
            raise ValueError("清單在檢查和開啟間被替換。")
        chunks: list[bytes] = []
        while chunk := os.read(descriptor, 1024 * 1024):
            chunks.append(chunk)
        contents = b"".join(chunks)
        after = os.fstat(descriptor)
    finally:
        os.close(descriptor)

    path_after = _lstat_without_symlink_components(path)
    if (
        not stat.S_ISREG(after.st_mode)
        or after.st_nlink != 1
        or path_after.st_dev != before.st_dev
        or path_after.st_ino != before.st_ino
        or _files_only_stat_identity(before) != _files_only_stat_identity(after)
        or _files_only_stat_identity(after) != _files_only_stat_identity(path_after)
    ):
        raise ValueError("讀取期間清單型態或中繼資料改變；拒絕使用。")

    try:
        text = contents.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"清單不是 UTF-8：{exc}") from exc

    targets: list[str] = []
    seen: set[str] = set()
    target_snapshots: dict[str, FilesOnlyTargetSnapshot] = {}
    for line_number, line in enumerate(text.splitlines(), start=1):
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        if "\x00" in value:
            raise ValueError(f"第 {line_number} 行含有 NUL 字元。")
        if not Path(value).is_absolute():
            raise ValueError(f"第 {line_number} 行不是絕對路徑：{value}")
        if any(part in {".", ".."} for part in value.split(os.sep)):
            raise ValueError(f"第 {line_number} 行含有非法路徑元件：{value}")
        normalized = os.path.normpath(value)
        if normalized in seen:
            continue
        snapshot = _files_only_target_snapshot(Path(normalized))
        seen.add(normalized)
        targets.append(normalized)
        target_snapshots[normalized] = snapshot

    if not targets:
        raise ValueError("純檔案預覽清單不可為空。")

    protection_manager = manager or DeleteManager(runtime)
    for target in targets:
        scan_source_reason = protection_manager._files_only_scan_source_reason(  # pyright: ignore[reportPrivateUsage]
            Path(target)
        )
        if scan_source_reason:
            raise ValueError(f"清單含有不可安全掃描的目標：{scan_source_reason}")
    if _files_only_stat_identity(after) != _files_only_stat_identity(
        _lstat_without_symlink_components(path)
    ):
        raise ValueError("清單在保護來源檢查期間被替換或改動；拒絕使用。")
    for target in targets:
        if _files_only_target_snapshot(Path(target)) != target_snapshots[target]:
            raise ValueError("目標在保護來源檢查期間改變；拒絕使用。")
    protected = protection_manager._collect_protections()  # pyright: ignore[reportPrivateUsage]
    if protected.errors:
        raise ValueError("無法完整檢查清單保護來源：" + "; ".join(protected.errors))
    list_aliases = _path_aliases(path)
    for item in protected.paths:
        item_aliases = _path_aliases(item.path)
        if item.container:
            overlaps = any(
                _is_ancestor_or_same(candidate, protected_alias)
                for candidate in list_aliases
                for protected_alias in item_aliases
            )
        else:
            overlaps = any(
                _paths_overlap(candidate, protected_alias)
                for candidate in list_aliases
                for protected_alias in item_aliases
            )
        if overlaps:
            raise ValueError(f"清單路徑受保護：{item.path}（來源：{item.source}）。")

    final_path_info = _lstat_without_symlink_components(path)
    if _files_only_stat_identity(after) != _files_only_stat_identity(final_path_info):
        raise ValueError("清單在讀取後被替換或改動；拒絕使用。")
    snapshot = TargetListSnapshot(
        mtime_ns=after.st_mtime_ns,
        size=after.st_size,
        inode=after.st_ino,
        sha256=hashlib.sha256(contents).hexdigest(),
        device=after.st_dev,
        mode=after.st_mode,
        links=after.st_nlink,
        ctime_ns=after.st_ctime_ns,
    )
    return targets, snapshot, target_snapshots


def _files_only_stat_identity(info: os.stat_result) -> tuple[int, ...]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _read_target_list(path: Path) -> tuple[list[str], TargetListSnapshot]:
    snapshot, contents = _snapshot_target_list(path)
    try:
        text = contents.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ValueError(f"清單不是 UTF-8：{exc}") from exc

    targets: list[str] = []
    seen: set[str] = set()
    for line_number, line in enumerate(text.splitlines(), start=1):
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        if "\x00" in value:
            raise ValueError(f"第 {line_number} 行含有 NUL 字元。")
        target = Path(value)
        if not target.is_absolute():
            raise ValueError(f"第 {line_number} 行不是絕對路徑：{value}")
        normalized = os.path.normpath(value)
        if normalized not in seen:
            seen.add(normalized)
            targets.append(normalized)
    return targets, snapshot


def _recent_conversation_path_matches(
    manager: DeleteManager, targets: set[str], *, now_ns: int
) -> tuple[set[str], str | None]:
    cutoff_ns = now_ns - _RECENT_CONVERSATION_WINDOW_NS
    target_paths = {_lexical_absolute(Path(target).expanduser()): target for target in targets}
    recent_codex_files: list[Path] = []
    recent_claude_files: list[Path] = []
    walk_errors: list[str] = []

    def on_walk_error(exc: OSError) -> None:
        walk_errors.append(str(exc))

    codex_root = manager.runtime.home / ".codex/sessions"
    if codex_root.is_dir():
        for current, directories, filenames in os.walk(codex_root, onerror=on_walk_error):
            directories.sort()
            recent_codex_files.extend(
                Path(current) / filename
                for filename in filenames
                if filename.startswith("rollout-") and filename.endswith(".jsonl")
            )

    claude_root = manager.runtime.home / ".claude/projects"
    if claude_root.is_dir():
        try:
            project_directories = sorted(path for path in claude_root.iterdir() if path.is_dir())
        except OSError as exc:
            walk_errors.append(f"{claude_root}: {exc}")
            project_directories = []
        for project_directory in project_directories:
            try:
                recent_claude_files.extend(
                    path for path in project_directory.iterdir() if path.name.endswith(".jsonl")
                )
            except OSError as exc:
                walk_errors.append(f"{project_directory}: {exc}")

    matches: set[str] = set()

    def record_cwd(value: object) -> None:
        if not isinstance(value, str) or not value:
            return
        cwd = Path(value).expanduser()
        if not cwd.is_absolute():
            return
        candidate = _lexical_absolute(cwd)
        while True:
            target = target_paths.get(candidate)
            if target is not None:
                matches.add(target)
            parent = candidate.parent
            if parent == candidate:
                break
            candidate = parent

    def recent_file(path: Path) -> bool:
        try:
            info = path.stat(follow_symlinks=False)
        except OSError as exc:
            walk_errors.append(f"{path}: {exc}")
            return False
        return stat.S_ISREG(info.st_mode) and info.st_mtime_ns >= cutoff_ns

    for path in recent_codex_files:
        if not recent_file(path):
            continue
        try:
            with path.open(encoding="utf-8") as handle:
                first_line = handle.readline()
        except OSError as exc:
            walk_errors.append(f"{path}: {exc}")
            continue
        try:
            record = json.loads(first_line)
        except json.JSONDecodeError:
            continue
        if not _is_string_keyed_dict(record):
            continue
        payload = record.get("payload")
        if _is_string_keyed_dict(payload):
            record_cwd(payload.get("cwd"))

    for path in recent_claude_files:
        if not recent_file(path):
            continue
        try:
            with path.open(encoding="utf-8") as handle:
                for line in handle:
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if _is_string_keyed_dict(record):
                        record_cwd(record.get("cwd"))
        except OSError as exc:
            walk_errors.append(f"{path}: {exc}")

    if walk_errors:
        return matches, "；".join(walk_errors)
    return matches, None


def _is_unborn_empty_repo(manager: DeleteManager, git_root: Path) -> bool:
    result = manager.run_command(
        ["git", "-C", str(git_root), "rev-list", "--all", "--count"],
        cwd=git_root,
    )
    return result.returncode == 0 and result.stdout.strip() == "0"


def assess_recent_use(
    manager: DeleteManager,
    target: str,
    *,
    now_ns: int | None = None,
    refresh_conversations: bool = False,
) -> RecentUseAssessment:
    path = _lexical_absolute(Path(target).expanduser())
    if not path.is_dir():
        return RecentUseAssessment(applicable=False)

    observed_ns = now_ns or time.time_ns()
    cutoff_ns = observed_ns - _RECENT_USE_WINDOW_NS
    cutoff_48h_ns = observed_ns - _RECENT_CONVERSATION_WINDOW_NS
    check_48h = manager._archive_proof_index is not None  # pyright: ignore[reportPrivateUsage]
    errors: list[str] = []
    unborn_commit_errors: list[str] = []
    signals: list[str] = []
    git_roots: list[Path] = []
    recent_file: Path | None = None
    recent_48h_file: Path | None = None
    walk_errors: list[str] = []
    walk_48h_errors: list[str] = []

    def on_file_walk_error(exc: OSError) -> None:
        walk_errors.append(str(exc))

    for current, directories, filenames in os.walk(path, onerror=on_file_walk_error):
        if ".git" in directories or ".git" in filenames:
            git_roots.append(Path(current))
        directories[:] = sorted(name for name in directories if name != ".git")
        if recent_file is None or (check_48h and recent_48h_file is None):
            for filename in sorted(filenames):
                if filename == ".git":
                    continue
                file_path = Path(current) / filename
                try:
                    info = file_path.stat(follow_symlinks=False)
                except OSError as exc:
                    walk_errors.append(f"{file_path}: {exc}")
                    continue
                if stat.S_ISREG(info.st_mode):
                    if recent_file is None and info.st_mtime_ns >= cutoff_ns:
                        recent_file = file_path
                    if check_48h and recent_48h_file is None and info.st_mtime_ns >= cutoff_48h_ns:
                        recent_48h_file = file_path
                    if recent_file is not None and (not check_48h or recent_48h_file is not None):
                        break

    for git_root in git_roots:
        gitdir_result = manager.run_command(
            [
                "git",
                "-C",
                str(git_root),
                "rev-parse",
                "--path-format=absolute",
                "--git-dir",
            ],
            cwd=git_root,
        )
        if gitdir_result.returncode != 0:
            errors.append(f"無法解析 {git_root} 的 gitdir：{_command_error(gitdir_result)}")
            continue
        gitdir = Path(gitdir_result.stdout.strip())
        if not gitdir.is_absolute():
            errors.append(f"{git_root} 的 gitdir 不是絕對路徑。")
            continue

        root_label = "." if git_root == path else str(git_root.relative_to(path))
        recent_head_paths: list[str] = []
        for relative in ("HEAD", "logs/HEAD"):
            metadata_path = gitdir / relative
            try:
                modified_ns = metadata_path.stat().st_mtime_ns
            except FileNotFoundError:
                if relative == "HEAD":
                    errors.append(f"{git_root} 的 gitdir/HEAD 不存在。")
                continue
            except OSError as exc:
                errors.append(f"無法讀取 {metadata_path} 時間：{exc}")
                continue
            if modified_ns >= cutoff_ns:
                modified_at = datetime.fromtimestamp(modified_ns / 1_000_000_000, UTC).isoformat(
                    timespec="seconds"
                )
                recent_head_paths.append(f"{relative} ({modified_at})")
            if check_48h and recent_48h_file is None and modified_ns >= cutoff_48h_ns:
                recent_48h_file = metadata_path
        if recent_head_paths:
            signals.append(f"(a) {root_label} gitdir " + ", ".join(recent_head_paths))

        commit_result = manager.run_command(
            ["git", "-C", str(git_root), "log", "-1", "--format=%ct"],
            cwd=git_root,
        )
        if commit_result.returncode != 0:
            commit_error = (
                f"無法讀取 {git_root} 最後一次 commit 時間：" + _command_error(commit_result)
            )
            if check_48h and _is_unborn_empty_repo(manager, git_root):
                unborn_commit_errors.append(commit_error)
            else:
                errors.append(commit_error)
        else:
            try:
                commit_ns = int(commit_result.stdout.strip()) * 1_000_000_000
            except ValueError:
                errors.append(f"{git_root} 最後一次 commit 時間格式無效。")
            else:
                if commit_ns >= cutoff_ns:
                    commit_at = datetime.fromtimestamp(commit_ns / 1_000_000_000, UTC).isoformat(
                        timespec="seconds"
                    )
                    signals.append(f"(b) {root_label} 最後一次 commit {commit_at}")

    if recent_file is not None:
        try:
            relative_file = recent_file.relative_to(path)
        except ValueError:
            relative_file = recent_file
        signals.append(f"(c) 工作目錄檔案 {relative_file}")
    elif walk_errors:
        errors.append("無法完整檢查工作目錄檔案時間：" + "；".join(walk_errors))

    recent_48h_signal: str | None = None
    if check_48h:
        if recent_48h_file is not None:
            try:
                rel_48h = recent_48h_file.relative_to(path)
            except ValueError:
                rel_48h = recent_48h_file
            recent_48h_signal = str(rel_48h)
        elif walk_errors:
            walk_48h_errors.extend(walk_errors)

    manager.prepare_recent_conversation_paths(
        {str(path)},
        now_ns=observed_ns,
        refresh=refresh_conversations,
    )
    if str(path) in manager.recent_conversation_paths:
        signals.append("(d) 48 小時內對話工作目錄位於此路徑或其子目錄")
    if manager.recent_conversation_error:
        errors.append("近期對話工作目錄中繼資料讀取失敗：" + manager.recent_conversation_error)

    return RecentUseAssessment(
        applicable=True,
        signals=tuple(signals),
        error="；".join(errors) if errors else None,
        unborn_commit_errors=tuple(unborn_commit_errors),
        recent_48h_signal=recent_48h_signal,
        recent_48h_error="；".join(walk_48h_errors) if walk_48h_errors else None,
    )


def _recent_use_status(
    manager: DeleteManager,
    target: str,
    *,
    refresh_conversations: bool = False,
    cached_only: bool = False,
) -> tuple[str | None, tuple[str, ...]]:
    key = str(_lexical_absolute(Path(target).expanduser()))
    assessment = manager.recent_use_assessments.get(key)
    if refresh_conversations:
        assessment = None
    if assessment is None:
        if cached_only:
            return None, ()
        assessment = assess_recent_use(manager, target, refresh_conversations=refresh_conversations)
        manager.recent_use_assessments[key] = assessment
    if not assessment.applicable:
        return None, ()
    if assessment.recent:
        return "worktree 近期使用，保留：" + assessment.reason + "。", ()
    if assessment.error:
        return "無法完整確認 worktree 近期使用狀態：" + assessment.error + "；跳過。", ()
    return None, assessment.unborn_commit_errors


def _recent_use_block(
    manager: DeleteManager,
    target: str,
    *,
    refresh_conversations: bool = False,
    cached_only: bool = False,
) -> str | None:
    reason, unborn_errors = _recent_use_status(
        manager,
        target,
        refresh_conversations=refresh_conversations,
        cached_only=cached_only,
    )
    if reason:
        return reason
    if unborn_errors and manager._archive_proof_index is None:  # pyright: ignore[reportPrivateUsage]
        return (
            "無法完整確認 worktree 近期使用狀態："
            + "；".join(unborn_errors)
            + "；跳過。"
        )
    return None


def _write_batch_summary(
    targets: list[str],
    decisions: list[Decision],
    output: TextIO,
    private_sizes: dict[str, PrivateSize],
) -> tuple[int, int]:
    allowed = sum(1 for decision in decisions if decision.allowed)
    blocked = len(decisions) - allowed
    releasable_bytes = sum(decision.size_bytes or 0 for decision in decisions if decision.allowed)
    private_files: dict[tuple[int, int], int] = {}
    private_unknown = False
    for decision in decisions:
        if decision.allowed:
            measurement = private_sizes.get(decision.target, PrivateSize(None))
            if measurement.files is None:
                private_unknown = True
            else:
                private_files.update(measurement.files)
    private_total = None if private_unknown else sum(private_files.values())
    output.write(
        f"批次摘要：總數 {len(targets)}，允許 {allowed}，擋下 {blocked}，"
        f"邏輯大小合計 {_format_size(releasable_bytes)}，"
        f"APFS 私有大小合計 {_format_size(private_total)}\n"
    )
    output.write("複本之間共用的區塊不在私有大小內，實際回收以執行後的 df 差值為準。\n")
    output.write("移到 Trash 後空間可能尚未釋放。\n")
    if private_total is not None and private_total <= NEAR_ZERO_RECLAIM_BYTES and allowed:
        output.write(
            "批次私有大小合計接近 0；複本共用區塊可能要整組刪除才會釋出，請執行：\n"
            f"cd {CANONICAL_REPO} && {CANONICAL_REPO}/.venv/bin/python -B "
            "tools/msa_clone_group_reclaim.py\n"
        )
    output.flush()
    return allowed, blocked


def _write_confirmation_summary(
    targets: list[str],
    decisions: list[Decision],
    output: TextIO,
    private_sizes: dict[str, PrivateSize],
) -> None:
    deadline = datetime.now(timezone(timedelta(hours=8))) + timedelta(
        seconds=CONFIRMATION_TIMEOUT_SECONDS
    )
    output.write("\n========== 執行確認摘要 ==========\n")
    _write_batch_summary(targets, decisions, output, private_sizes)
    output.write(
        f"確認逾時：{CONFIRMATION_TIMEOUT_SECONDS} 秒；"
        f"等待截止台北時間：{deadline:%Y-%m-%d %H:%M:%S %z}\n"
    )
    output.write(
        "確認期間若主 checkout 快轉至 origin/main，會依新 HEAD 逐項重查；"
        "origin/main 前進但刪除工具的相依檔沒變時照常執行；"
        "其他安全檢查變動仍會整批取消。\n"
    )
    output.write("==================================\n")


def _record_batch_block(
    manager: DeleteManager,
    target: str,
    reason: str,
    output: TextIO,
    *,
    result: str = "BLOCKED_ON_RECHECK",
    size_bytes: int | None = None,
) -> bool:
    blocked = Decision(False, target, Path(target), "none", size_bytes, reason)
    manager.print_result(blocked, output)
    return manager.record(blocked, result) != 2


def _batch_stop_report(
    output: TextIO, completed: list[str], unprocessed: list[str], reason: str
) -> None:
    output.write(f"批次停止：{reason}\n")
    output.write(f"已完成項目（{len(completed)}）：\n")
    output.write("\n".join(completed) if completed else "（無）")
    output.write(f"\n未處理項目（{len(unprocessed)}）：\n")
    output.write("\n".join(unprocessed) if unprocessed else "（無）")
    output.write("\n")
    output.flush()


def _write_execution_summary(
    output: TextIO,
    *,
    successes: int,
    blocked: int,
    failed_paths: list[str],
    unprocessed: list[str],
) -> None:
    output.write(
        f"批次結尾摘要：成功 {successes}，擋下 {blocked}，失敗 {len(failed_paths)}，"
        f"未處理 {len(unprocessed)}。\n"
    )
    output.write("失敗路徑：\n")
    output.write("\n".join(failed_paths) if failed_paths else "（無）")
    output.write("\n")
    output.flush()


def _execute_batch(
    manager: DeleteManager,
    list_path: Path,
    list_snapshot: TargetListSnapshot,
    targets: list[str],
    decisions: list[Decision],
    input_stream: TextIO,
    output: TextIO,
) -> int:
    allowed_targets = [
        (target, decision)
        for target, decision in zip(targets, decisions, strict=True)
        if decision.allowed
    ]
    initially_blocked = len(decisions) - len(allowed_targets)
    if not allowed_targets:
        output.write("沒有允許項目可執行。\n")
        output.flush()
        _write_execution_summary(
            output,
            successes=0,
            blocked=initially_blocked,
            failed_paths=[],
            unprocessed=[],
        )
        return 1 if decisions else 0

    if not _is_interactive(input_stream):
        reason = "--execute 拒絕：stdin 不是互動終端，無法確認。"
        log_failed = False
        for target, decision in allowed_targets:
            if not _record_batch_block(
                manager, target, reason, output, result="BLOCKED", size_bytes=decision.size_bytes
            ):
                log_failed = True
                break
        output.write(reason + "\n")
        if log_failed:
            output.write("紀錄失敗；整批停止。\n")
        output.flush()
        _write_execution_summary(
            output,
            successes=0,
            blocked=len(targets),
            failed_paths=[],
            unprocessed=[],
        )
        return 1

    if any(
        decision.action in {"trash_file", "trash_directory"}
        for _target, decision in allowed_targets
    ):
        trash_error = _trash_write_preflight(manager.runtime.trash)
        if trash_error:
            for target, decision in allowed_targets:
                if not _record_batch_block(
                    manager,
                    target,
                    trash_error,
                    output,
                    result="BLOCKED",
                    size_bytes=decision.size_bytes,
                ):
                    output.write("紀錄失敗；整批停止。\n")
                    _write_execution_summary(
                        output,
                        successes=0,
                        blocked=len(targets),
                        failed_paths=[],
                        unprocessed=[],
                    )
                    return 2
            output.write(trash_error + "\n")
            output.flush()
            _write_execution_summary(
                output,
                successes=0,
                blocked=len(targets),
                failed_paths=[],
                unprocessed=[],
            )
            return 1

    _write_confirmation_summary(targets, decisions, output, manager.private_sizes)
    output.write("請輸入一次小寫 y 確認執行整批：")
    output.flush()
    confirmation = _read_confirmation(input_stream)
    if confirmation is None:
        reason = f"確認逾時（{CONFIRMATION_TIMEOUT_SECONDS} 秒未回應）；整批沒有變更目標。"
        for target, decision in allowed_targets:
            if not _record_batch_block(
                manager,
                target,
                reason,
                output,
                result="CONFIRMATION_TIMED_OUT",
                size_bytes=decision.size_bytes,
            ):
                output.write("紀錄失敗；整批停止。\n")
                _write_execution_summary(
                    output,
                    successes=0,
                    blocked=len(targets),
                    failed_paths=[],
                    unprocessed=[],
                )
                return 2
        output.write("確認逾時；整批未執行。\n")
        output.flush()
        _write_execution_summary(
            output,
            successes=0,
            blocked=len(targets),
            failed_paths=[],
            unprocessed=[],
        )
        return 1
    if confirmation.strip() != "y":
        for target, decision in allowed_targets:
            if not _record_batch_block(
                manager,
                target,
                "未輸入小寫 y；沒有變更目標。",
                output,
                result="CONFIRMATION_DECLINED",
                size_bytes=decision.size_bytes,
            ):
                output.write("紀錄失敗；整批停止。\n")
                _write_execution_summary(
                    output,
                    successes=0,
                    blocked=len(targets),
                    failed_paths=[],
                    unprocessed=[],
                )
                return 2
        output.write("未輸入小寫 y；整批未執行。\n")
        output.flush()
        _write_execution_summary(
            output,
            successes=0,
            blocked=len(targets),
            failed_paths=[],
            unprocessed=[],
        )
        return 1

    execution_guard = manager.execution_guard or _capture_execution_guard(manager.runtime)
    guard_recheck = _recheck_execution_guard(manager.runtime, execution_guard, output)
    if guard_recheck.reason is not None:
        for target, decision in allowed_targets:
            if not _record_batch_block(
                manager,
                target,
                guard_recheck.reason,
                output,
                result="BLOCKED_ON_RECHECK",
                size_bytes=decision.size_bytes,
            ):
                output.write("紀錄失敗；整批停止。\n")
                _write_execution_summary(
                    output,
                    successes=0,
                    blocked=len(targets),
                    failed_paths=[],
                    unprocessed=[],
                )
                return 2
        output.write("確認後 freshness 檢查未通過；整批未執行，請重新預覽。\n")
        output.flush()
        _write_execution_summary(
            output,
            successes=0,
            blocked=len(targets),
            failed_paths=[],
            unprocessed=[],
        )
        return 1

    if guard_recheck.head_advanced:
        manager.main_head_advanced = True
        manager.main_head_execute = guard_recheck.main_head_execute
        invalidated = manager._invalidate_head_dependent_caches()  # pyright: ignore[reportPrivateUsage]
        output.write("已作廢依舊 HEAD 建立的快取：\n")
        for cache_name in invalidated:
            output.write(f"- {cache_name}\n")

    try:
        current_snapshot, _ = _snapshot_target_list(list_path)
    except (OSError, ValueError) as exc:
        current_snapshot = None
        snapshot_error = str(exc)
    else:
        snapshot_error = ""
    if current_snapshot != list_snapshot:
        reason = (
            "清單在預覽或確認期間有變動；整批取消。"
            if not snapshot_error
            else f"無法重新確認清單：{snapshot_error}；整批取消。"
        )
        for target, decision in allowed_targets:
            if not _record_batch_block(
                manager,
                target,
                reason,
                output,
                result="BLOCKED_STALE_LIST",
                size_bytes=decision.size_bytes,
            ):
                output.write("紀錄失敗；整批停止。\n")
                _write_execution_summary(
                    output,
                    successes=0,
                    blocked=len(targets),
                    failed_paths=[],
                    unprocessed=[],
                )
                return 2
        output.write(reason + "\n")
        _write_execution_summary(
            output,
            successes=0,
            blocked=len(targets),
            failed_paths=[],
            unprocessed=[],
        )
        return 1

    if not guard_recheck.head_advanced:
        manager._reset_batch_snapshot()  # pyright: ignore[reportPrivateUsage]
    preview_proofs = dict(manager._archive_proofs)  # pyright: ignore[reportPrivateUsage]
    manager._clear_archive_proof_caches()  # pyright: ignore[reportPrivateUsage]
    manager._archive_proofs.clear()  # pyright: ignore[reportPrivateUsage]
    manager.prepare_recent_conversation_paths(targets, refresh=True)
    conversations_at = time.monotonic()
    completed: list[str] = []
    skipped: list[str] = []
    failed_paths: list[str] = []
    consecutive_move_failures = 0
    for index, (target, original_decision) in enumerate(allowed_targets):
        action_started = False
        try:
            if time.monotonic() - conversations_at >= PROTECTION_SNAPSHOT_MAX_AGE_SECONDS:
                manager.prepare_recent_conversation_paths(targets, refresh=True)
                conversations_at = time.monotonic()
            manager.recent_use_assessments.pop(
                str(_lexical_absolute(Path(target).expanduser())), None
            )
            stale_reason = _recent_use_block(manager, target)
            if stale_reason:
                if not _record_batch_block(
                    manager,
                    target,
                    stale_reason,
                    output,
                    size_bytes=original_decision.size_bytes,
                ):
                    raise RuntimeError("無法寫入 worktree freshness 擋下紀錄。")
                skipped.append(target)
                consecutive_move_failures = 0
                continue

            manager._worktree_process_assessments = None  # pyright: ignore[reportPrivateUsage]
            current = manager.evaluate(target)
            stale_reason = _recent_use_block(manager, target)
            if stale_reason:
                if not _record_batch_block(
                    manager,
                    target,
                    stale_reason,
                    output,
                    size_bytes=current.size_bytes,
                ):
                    raise RuntimeError("無法寫入 worktree freshness 擋下紀錄。")
                skipped.append(target)
                consecutive_move_failures = 0
                continue
            if not current.allowed or current.action != original_decision.action:
                manager.print_result(current, output)
                if manager.record(current, "BLOCKED_ON_RECHECK") == 2:
                    raise RuntimeError("無法寫入安全檢查擋下紀錄。")
                skipped.append(target)
                consecutive_move_failures = 0
                continue
            if current.path is not None and current.path in preview_proofs:
                prev_proof = preview_proofs[current.path]
                curr_proof = manager._archive_proofs.get(current.path)  # pyright: ignore[reportPrivateUsage]
                if (
                    curr_proof is None
                    or not curr_proof.verified
                    or curr_proof.marker_snapshot != prev_proof.marker_snapshot
                    or curr_proof.file_count != prev_proof.file_count
                    or curr_proof.total_size_bytes != prev_proof.total_size_bytes
                    or current.size_bytes != original_decision.size_bytes
                ):
                    if not _record_batch_block(
                        manager,
                        target,
                        "確認後封存證明、標記或檔案大小已改變；拒絕執行。",
                        output,
                        size_bytes=current.size_bytes,
                    ):
                        raise RuntimeError("無法寫入封存證明擋下紀錄。")
                    skipped.append(target)
                    consecutive_move_failures = 0
                    continue

            action_started = True
            outcome, detail = manager.execute_action(current)
            completed.append(target)
            consecutive_move_failures = 0
            result_decision = Decision(
                True,
                current.target,
                current.path,
                current.action,
                current.size_bytes,
                detail,
            )
            manager.print_result(result_decision, output)
            if manager.record(result_decision, outcome, extra={"detail": detail}) == 2:
                remaining = [item[0] for item in allowed_targets[index + 1 :]]
                _batch_stop_report(
                    output,
                    completed,
                    remaining,
                    "動作已完成，但無法寫入紀錄。",
                )
                _write_execution_summary(
                    output,
                    successes=len(completed),
                    blocked=initially_blocked + len(skipped),
                    failed_paths=failed_paths,
                    unprocessed=[item[0] for item in allowed_targets[index + 1 :]],
                )
                return 2
        except TrashMoveFailure as exc:
            failure = Decision(
                False,
                target,
                Path(target),
                original_decision.action,
                original_decision.size_bytes,
                str(exc),
            )
            manager.print_result(failure, output)
            try:
                record_status = manager.record(
                    failure,
                    "EXECUTION_FAILED",
                    extra={"detail": str(exc)},
                )
            except Exception as record_exc:
                record_status = 2
                record_detail = f"；紀錄例外：{type(record_exc).__name__}: {record_exc}"
            else:
                record_detail = ""
            failed_paths.append(target)
            consecutive_move_failures += 1
            if record_status == 2:
                failure_reason = "無法寫入移動失敗紀錄" + record_detail
                _batch_stop_report(
                    output,
                    completed,
                    [item[0] for item in allowed_targets[index + 1 :]],
                    failure_reason,
                )
                _write_execution_summary(
                    output,
                    successes=len(completed),
                    blocked=initially_blocked + len(skipped),
                    failed_paths=failed_paths,
                    unprocessed=[item[0] for item in allowed_targets[index + 1 :]],
                )
                return 2
            if not exc.safe_to_continue:
                _batch_stop_report(
                    output,
                    completed,
                    [item[0] for item in allowed_targets[index + 1 :]],
                    str(exc),
                )
                _write_execution_summary(
                    output,
                    successes=len(completed),
                    blocked=initially_blocked + len(skipped),
                    failed_paths=failed_paths,
                    unprocessed=[item[0] for item in allowed_targets[index + 1 :]],
                )
                return 2
            if consecutive_move_failures >= 3:
                stop_reason = "移到 Trash 連續 3 項失敗；整批停止。"
                _batch_stop_report(
                    output,
                    completed,
                    [item[0] for item in allowed_targets[index + 1 :]],
                    stop_reason,
                )
                _write_execution_summary(
                    output,
                    successes=len(completed),
                    blocked=initially_blocked + len(skipped),
                    failed_paths=failed_paths,
                    unprocessed=[item[0] for item in allowed_targets[index + 1 :]],
                )
                return 1
            continue
        except WorktreeRemovalTimedOut as exc:
            failure = Decision(
                False,
                target,
                Path(target),
                "worktree_remove",
                original_decision.size_bytes,
                str(exc),
                file_count=original_decision.file_count,
            )
            manager.print_result(failure, output)
            failed_paths.append(target)
            if manager.record(failure, "WORKTREE_REMOVE_TIMED_OUT") == 2:
                _batch_stop_report(
                    output,
                    completed,
                    [item[0] for item in allowed_targets[index + 1 :]],
                    "worktree 移除逾時，且無法寫入逾時紀錄。",
                )
                _write_execution_summary(
                    output,
                    successes=len(completed),
                    blocked=initially_blocked + len(skipped),
                    failed_paths=failed_paths,
                    unprocessed=[item[0] for item in allowed_targets[index + 1 :]],
                )
                return 2
            _batch_stop_report(
                output,
                completed,
                [item[0] for item in allowed_targets[index + 1 :]],
                str(exc),
            )
            _write_execution_summary(
                output,
                successes=len(completed),
                blocked=initially_blocked + len(skipped),
                failed_paths=failed_paths,
                unprocessed=[item[0] for item in allowed_targets[index + 1 :]],
            )
            return 1
        except Exception as exc:
            error_detail = f"{type(exc).__name__}: {exc}"
            failure = Decision(
                False,
                target,
                Path(target),
                "none",
                original_decision.size_bytes,
                f"批次執行失敗：{error_detail}",
            )
            manager.print_result(failure, output)
            failed_paths.append(target)
            try:
                record_status = manager.record(
                    failure,
                    "EXECUTION_FAILED" if action_started else "BATCH_STOPPED_UNEXPECTED_ERROR",
                    extra={"detail": error_detail},
                )
                if record_status == 2:
                    error_detail += "；無法寫入錯誤紀錄"
            except Exception as record_exc:
                error_detail += f"；紀錄例外：{type(record_exc).__name__}: {record_exc}"
            _batch_stop_report(
                output,
                completed,
                [item[0] for item in allowed_targets[index + 1 :]],
                error_detail,
            )
            _write_execution_summary(
                output,
                successes=len(completed),
                blocked=initially_blocked + len(skipped),
                failed_paths=failed_paths,
                unprocessed=[item[0] for item in allowed_targets[index + 1 :]],
            )
            return 2

    output.write(f"批次執行結束：完成 {len(completed)}，安全檢查後跳過 {len(skipped)}。\n")
    output.flush()
    _write_execution_summary(
        output,
        successes=len(completed),
        blocked=initially_blocked + len(skipped),
        failed_paths=failed_paths,
        unprocessed=[],
    )
    return 1 if failed_paths else 0


def _run_batch(
    list_path: Path,
    *,
    execute: bool,
    files_only_preview: bool = False,
    archive_proof_dirs: Iterable[Path] = (),
    runtime: Runtime,
    execution_guard: ExecutionGuardSnapshot,
    stdin: TextIO,
    stdout: TextIO,
) -> int:
    if files_only_preview and execute:
        raise ValueError("--files-only-preview 僅支援預覽，不能搭配 --execute。")
    manager = DeleteManager(
        runtime,
        execution_guard,
        archive_proof_dirs=archive_proof_dirs,
    )
    # Shared protection data may be reused during preview only. Execute batches
    # must collect fresh protections for every post-confirmation recheck.
    manager._batch_cache_enabled = not execute  # pyright: ignore[reportPrivateUsage]
    target_snapshots: dict[str, FilesOnlyTargetSnapshot] = {}
    if files_only_preview:
        targets, list_snapshot, target_snapshots = _read_files_only_target_list(
            list_path, runtime, manager
        )
    else:
        targets, list_snapshot = _read_target_list(list_path)
        manager._superseded_batch = [Path(target) for target in targets]  # pyright: ignore[reportPrivateUsage]
    if not files_only_preview:
        # Prime worktree metadata so the shared process scan covers the whole batch.
        manager._worktree_entries()  # pyright: ignore[reportPrivateUsage]
        manager.prepare_recent_conversation_paths(targets)
        recency_observed_ns = time.time_ns()
        for target in targets:
            manager.cache_recent_use_assessment(
                target,
                assess_recent_use(manager, target, now_ns=recency_observed_ns),
            )
    decisions: list[Decision] = []
    preview_error: str | None = None

    previous_optional_locks = os.environ.get("GIT_OPTIONAL_LOCKS")
    os.environ["GIT_OPTIONAL_LOCKS"] = "0"
    try:
        stdout.write(f"批次預覽：{len(targets)} 個唯一項目\n")
        for index, target in enumerate(targets, start=1):
            stdout.write(f"[{index}/{len(targets)}] ")
            try:
                if files_only_preview:
                    expected = target_snapshots[target]
                    current = _files_only_target_snapshot(Path(target))
                    if current != expected:
                        raise ValueError("目標在整批預檢後改變；拒絕使用。")
                if files_only_preview:
                    decision = manager.evaluate(target, files_only_preview=True)
                else:
                    decision = manager.evaluate(target)
                if (
                    files_only_preview
                    and _files_only_target_snapshot(Path(target)) != target_snapshots[target]
                ):
                    decision = Decision(
                        False,
                        target,
                        Path(target),
                        "none",
                        None,
                        "純檔案預覽期間目標型態或中繼資料改變；拒絕使用。",
                    )
            except Exception as exc:
                preview_error = f"{type(exc).__name__}: {exc}"
                decision = Decision(
                    False,
                    target,
                    Path(target),
                    "none",
                    None,
                    f"預覽檢查發生錯誤：{type(exc).__name__}: {exc}",
                )
            manager.print_decision(decision, stdout)
            record_status = manager.record(
                decision, "PREVIEW_ONLY" if decision.allowed else "BLOCKED"
            )
            decisions.append(decision)
            if files_only_preview:
                stdout.flush()
            if record_status == 2:
                stdout.write("紀錄失敗；停止批次預覽。\n")
                stdout.flush()
                _write_batch_summary(
                    targets[: len(decisions)], decisions, stdout, manager.private_sizes
                )
                return 2

        allowed, blocked = _write_batch_summary(targets, decisions, stdout, manager.private_sizes)
        if not execute:
            return 0
        if preview_error is not None:
            stdout.write(f"批次因預覽錯誤停止，沒有執行：{preview_error}\n")
            return 2
        if allowed == 0 and blocked == 0:
            return 0
        manager._superseded_hashes.clear()  # pyright: ignore[reportPrivateUsage]
        return _execute_batch(
            manager,
            list_path,
            list_snapshot,
            targets,
            decisions,
            stdin,
            stdout,
        )
    finally:
        if previous_optional_locks is None:
            os.environ.pop("GIT_OPTIONAL_LOCKS", None)
        else:
            os.environ["GIT_OPTIONAL_LOCKS"] = previous_optional_locks


def _main(
    argv: list[str] | None = None,
    *,
    runtime: Runtime | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    action_args = list(sys.argv[1:] if argv is None else argv)
    active_runtime = runtime or default_runtime()
    input_stream = stdin or sys.stdin
    output_stream = stdout or sys.stdout
    parser = argparse.ArgumentParser(
        description="預覽或安全移到 Trash／移除乾淨的 worktree",
        allow_abbrev=False,
    )
    parser.add_argument("--execute", action="store_true", help="互動確認後才執行；必須輸入 y")
    parser.add_argument("--from-list", type=Path, help="從檔案讀取絕對路徑清單")
    parser.add_argument(
        "--files-only-preview",
        action="store_true",
        help="僅預覽清單中的一般檔案，不掃描近期對話工作目錄",
    )
    parser.add_argument(
        "--archive-proof",
        type=Path,
        action="append",
        default=[],
        help="pack.py 封存證明資料夾（含 done.jsonl 與 *.hashes.jsonl），可重複指定",
    )
    parser.add_argument("target", nargs="?", help="一個絕對路徑或 launchd label")
    args = parser.parse_args(action_args)
    if args.files_only_preview:
        if args.execute:
            parser.error("--files-only-preview 不能搭配 --execute。")
        if args.archive_proof:
            parser.error("--files-only-preview 不能搭配 --archive-proof。")
        if args.from_list is None:
            parser.error("--files-only-preview 必須搭配 --from-list。")
        if args.target is not None:
            parser.error("--files-only-preview 不接受單一目標。")
    execution_guard = (
        ExecutionGuardSnapshot(None, None, None)
        if args.files_only_preview
        else _capture_execution_guard(active_runtime)
    )
    freshness_status = check_main_freshness(
        "msa_delete",
        action_args,
        repo_path=active_runtime.main_checkout or active_runtime.repo,
        stdout=output_stream,
        stderr=output_stream,
    )
    if freshness_status:
        return freshness_status
    if args.from_list is not None:
        if args.target is not None:
            parser.error("不能同時使用 --from-list 和單一目標。")
        try:
            return _run_batch(
                args.from_list,
                execute=args.execute,
                files_only_preview=args.files_only_preview,
                archive_proof_dirs=tuple(args.archive_proof),
                runtime=active_runtime,
                execution_guard=execution_guard,
                stdin=input_stream,
                stdout=output_stream,
            )
        except (OSError, UnicodeError, ValueError) as exc:
            output_stream.write(f"清單拒絕：{exc}\n")
            return 2
    if args.target is None:
        parser.error("必須指定一個目標或 --from-list。")
    return DeleteManager(
        active_runtime,
        execution_guard,
        archive_proof_dirs=tuple(args.archive_proof),
    ).run(
        args.target,
        execute=args.execute,
        stdin=input_stream,
        stdout=output_stream,
    )


def _data_volume_available() -> tuple[int | None, str | None]:
    try:
        result = subprocess.run(
            ["df", "-k", "/System/Volumes/Data"],
            capture_output=True,
            text=True,
            check=True,
            timeout=30,
        )
        return int(result.stdout.splitlines()[-1].split()[3]) * 1024, None
    except (OSError, ValueError, IndexError, subprocess.SubprocessError) as exc:
        return None, str(exc)


def main(
    argv: list[str] | None = None,
    *,
    runtime: Runtime | None = None,
    stdin: TextIO | None = None,
    stdout: TextIO | None = None,
) -> int:
    action_args = list(sys.argv[1:] if argv is None else argv)
    version_status = check_official_tool_version(
        "msa_delete", action_args, tool_path=Path(__file__), stdout=stdout, stderr=stdout
    )
    if version_status:
        return version_status
    if "--execute" not in action_args or "--files-only-preview" in action_args:
        return _main(action_args, runtime=runtime, stdin=stdin, stdout=stdout)
    output = stdout or sys.stdout
    active_runtime = runtime or default_runtime()
    try:
        active_runtime.log_root.mkdir(parents=True, exist_ok=True)
        lock_file = (active_runtime.log_root / "msa_delete.execute.lock").open(
            "a+", encoding="utf-8", errors="replace"
        )
    except OSError as exc:
        output.write(f"無法開啟執行鎖：{exc}\n")
        return 2
    with lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            lock_file.seek(0)
            owner = lock_file.read().strip() or "pid、開始時間未知"
            output.write(f"另一份 msa_delete --execute 正在執行（{owner}）；請等它結束。\n")
            output.flush()
            return 3
        except OSError as exc:
            output.write(f"無法取得執行鎖：{exc}\n")
            return 2
        lock_file.seek(0)
        lock_file.truncate()
        lock_file.write(f"pid={os.getpid()}，開始時間={datetime.now(UTC).isoformat()}")
        lock_file.flush()
        return _run_locked(action_args, active_runtime, stdin, output)


def _run_locked(
    action_args: list[str],
    runtime: Runtime,
    stdin: TextIO | None,
    output: TextIO,
) -> int:
    before, before_error = _data_volume_available()
    try:
        return _main(action_args, runtime=runtime, stdin=stdin, stdout=output)
    finally:
        after, after_error = _data_volume_available()
        delta = after - before if before is not None and after is not None else None
        before_detail = f"（{before_error}）" if before_error else ""
        after_detail = f"（{after_error}）" if after_error else ""
        output.write(f"df 執行前可用量：{_format_size(before)}{before_detail}\n")
        output.write(f"df 執行後可用量：{_format_size(after)}{after_detail}\n")
        output.write(
            f"df 可用量差值：{delta:+d} B\n" if delta is not None else "df 可用量差值：未知\n"
        )


if __name__ == "__main__":
    raise SystemExit(main())
