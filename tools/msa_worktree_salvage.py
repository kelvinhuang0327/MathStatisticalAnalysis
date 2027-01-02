#!/usr/bin/env python3
"""Preserve dirty worktrees before an owner-confirmed removal."""

from __future__ import annotations

import argparse
import dataclasses
import datetime as dt
import fcntl
import hashlib
import json
import os
import secrets
import stat
import subprocess
import sys
import tarfile
import tempfile
import time
from collections.abc import Collection
from pathlib import Path
from typing import Any, cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from tools import msa_delete, msa_main_freshness, msa_stale_clones

GIB = 1024**3
LOCKED_REASON_PREFIX = "git 鎖定\N{FULLWIDTH COLON}"
UNSUPPORTED_REASON_PREFIX = "不支援的內容\N{FULLWIDTH COLON}"
_RECENT_USE_ERROR_PREFIX = "無法完整確認 worktree 近期使用狀態\N{FULLWIDTH COLON}"
_RECENT_USE_ERROR_SUFFIX = "\N{FULLWIDTH SEMICOLON}跳過。"
MAX_BATCH_BYTES = GIB - 1024 * 1024


class UnsupportedWorktreeContentError(ValueError):
    """Raised when a single worktree contains content salvage does not support."""


def count_unsupported(kept: dict[str, list[str]]) -> int:
    return sum(
        1
        for reasons in kept.values()
        if any(reason.startswith(UNSUPPORTED_REASON_PREFIX) for reason in reasons)
    )


def _nested_invalid_gitfile_reason(tree: Path, reason: str) -> str | None:
    """Return an unsupported-content reason iff reason is solely nested invalid gitfile(s)."""
    if not (
        reason.startswith(_RECENT_USE_ERROR_PREFIX)
        and reason.endswith(_RECENT_USE_ERROR_SUFFIX)
    ):
        return None
    body = reason.removeprefix(_RECENT_USE_ERROR_PREFIX).removesuffix(_RECENT_USE_ERROR_SUFFIX)
    parts = [part.strip() for part in body.split("\N{FULLWIDTH SEMICOLON}") if part.strip()]
    if not parts:
        return None
    tree_abs = msa_delete._lexical_absolute(tree)  # pyright: ignore[reportPrivateUsage]
    nested_paths: list[str] = []
    for part in parts:
        marker = " 的 gitdir\N{FULLWIDTH COLON}"
        if not part.startswith("無法解析 ") or marker not in part:
            return None
        raw_root, detail = part.removeprefix("無法解析 ").split(marker, 1)
        if "fatal: invalid gitfile format:" not in detail:
            return None
        git_root = msa_delete._lexical_absolute(Path(raw_root))  # pyright: ignore[reportPrivateUsage]
        if git_root == tree_abs or not git_root.is_relative_to(tree_abs):
            return None
        nested_paths.append(git_root.relative_to(tree_abs).as_posix() + "/.git")
    return f"nested invalid gitfile: {', '.join(nested_paths)}"
TAIPEI = dt.timezone(dt.timedelta(hours=8))
MAIN = msa_delete.CANONICAL_REPO
SCRATCH = MAIN / ".task-data/_scratch"
SALVAGE_ROOT = SCRATCH / "worktree-salvage"
LOG_ROOT = SCRATCH / "msa_worktree_salvage_log"
IGNORED_ARCHIVE = "ignored.tar.gz"
IGNORED_MAX_FILE_BYTES = 50 * 1024**2
IGNORED_MAX_TOTAL_BYTES = 100 * 1024**2


def git(repo: Path, *args: str, env: dict[str, str] | None = None) -> bytes:
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(repo), *args],
        capture_output=True,
        env=env,
        check=False,
    )
    if result.returncode:
        raise RuntimeError(
            f"git {args[0]} failed: {result.stderr.decode(errors='replace').strip()}"
        )
    return result.stdout


def git_ok(repo: Path, *args: str) -> bool:
    result = subprocess.run(
        ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(repo), *args],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    if result.returncode not in (0, 1):
        raise RuntimeError(f"git {args[0]} failed: {result.returncode}")
    return result.returncode == 0


def names(data: bytes) -> list[str]:
    return [os.fsdecode(item) for item in data.split(b"\0") if item]


def sha(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as source:
        while chunk := source.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def metadata_for_file(repo: Path, name: str) -> dict[str, object]:
    relative = Path(name)
    if relative.is_absolute() or ".." in relative.parts or not relative.parts:
        raise UnsupportedWorktreeContentError("unsafe Git filename")
    current = repo
    for part in relative.parts[:-1]:
        current = current / part
        if current.is_symlink():
            raise UnsupportedWorktreeContentError(f"symlink parent: {name}")
    target = repo / relative
    try:
        info = target.lstat()
    except FileNotFoundError:
        return {"kind": "missing"}
    if stat.S_ISLNK(info.st_mode):
        return {
            "kind": "symlink",
            "sha256": hashlib.sha256(os.fsencode(os.readlink(target))).hexdigest(),
        }
    if not stat.S_ISREG(info.st_mode):
        raise UnsupportedWorktreeContentError(f"non-regular file: {name}")
    return {"kind": "file", "mode": stat.S_IMODE(info.st_mode), "sha256": sha(target)}


def snapshot(repo: Path) -> dict[str, Any]:
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    flags = git(repo, "ls-files", "-v", "-z").split(b"\0")
    if any(entry and not entry.startswith(b"H ") for entry in flags):
        raise UnsupportedWorktreeContentError("unsupported index flags")
    stage = git(repo, "ls-files", "--stage", "-z")
    status = git(repo, "status", "--porcelain=v2", "-z", "--untracked-files=no")
    if any(record.startswith((b"1 .A ", b"2 .A ")) for record in status.split(b"\0")):
        raise UnsupportedWorktreeContentError("intent-to-add index entries are unsupported")
    if any(entry.startswith(b"160000 ") for entry in stage.split(b"\0")):
        raise UnsupportedWorktreeContentError("submodules are not supported")
    branch = (
        git(repo, "symbolic-ref", "--quiet", "--short", "HEAD").decode().strip()
        if git_ok(repo, "symbolic-ref", "--quiet", "HEAD")
        else None
    )
    changed = set(
        names(git(repo, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z", "HEAD"))
    )
    changed.update(
        names(
            git(
                repo,
                "diff",
                "--cached",
                "--no-ext-diff",
                "--no-textconv",
                "--name-only",
                "-z",
                "HEAD",
            )
        )
    )
    changed.update(names(git(repo, "diff", "--no-ext-diff", "--no-textconv", "--name-only", "-z")))
    untracked = names(git(repo, "ls-files", "--others", "--exclude-standard", "-z"))
    for name in untracked:
        target = repo / name
        if target.is_symlink():
            link = Path(os.readlink(target))
            if link.is_absolute() or not (target.parent / link).resolve().is_relative_to(
                repo.resolve()
            ):
                raise UnsupportedWorktreeContentError(f"untracked symlink leaves worktree: {name}")
    changed.update(untracked)
    if git(repo, "ls-files", "--unmerged", "-z"):
        raise UnsupportedWorktreeContentError("unmerged index")
    files = {name: metadata_for_file(repo, name) for name in sorted(changed)}
    index = hashlib.sha256(stage).hexdigest()
    return {
        "head": head,
        "branch": branch,
        "files": files,
        "index_sha256": index,
        "untracked": untracked,
    }


def _rebuildable_dir_name(name: str) -> bool:
    return name in msa_delete._REGENERABLE_CACHE_DIRECTORIES  # pyright: ignore[reportPrivateUsage]


def _rebuildable_file_name(name: str) -> bool:
    return name in (".DS_Store", ".coverage") or name.endswith((".pyc", ".pyo"))


def plan_ignored(
    repo: Path, status_lines: tuple[str, ...]
) -> tuple[list[dict[str, Any]], list[str]]:
    """List non-rebuildable ignored files to pack, or the reasons they cannot be packed."""
    reasons: set[str] = set()
    found: dict[str, int] = {}

    def add_file(relative: str, info: os.stat_result) -> None:
        if stat.S_ISREG(info.st_mode):
            found[relative] = info.st_size
        else:
            reasons.add(f"ignored non-regular file: {relative}")

    for line in status_lines:
        raw = msa_delete.ignored_status_path(line)
        relative_path = Path(raw.rstrip("/")) if raw else Path()
        if (
            not raw
            or relative_path.is_absolute()
            or ".." in relative_path.parts
            or not relative_path.parts
        ):
            reasons.add(f"ignored unsafe path: {line}")
            continue
        current = repo
        symlink_parent = False
        for part in relative_path.parts[:-1]:
            current = current / part
            if current.is_symlink():
                symlink_parent = True
        if symlink_parent:
            reasons.add(f"ignored symlink parent: {relative_path.as_posix()}")
            continue
        target = repo / relative_path
        try:
            info = target.lstat()
        except FileNotFoundError:
            reasons.add(f"ignored path vanished: {relative_path.as_posix()}")
            continue
        if stat.S_ISLNK(info.st_mode):
            reasons.add(f"ignored symlink: {relative_path.as_posix()}")
        elif stat.S_ISDIR(info.st_mode):
            for root, dirs, files in os.walk(target, followlinks=False):
                root_path = Path(root)
                kept_dirs: list[str] = []
                for name in dirs:
                    child = root_path / name
                    if child.is_symlink():
                        reasons.add(f"ignored symlink: {child.relative_to(repo).as_posix()}")
                    elif not _rebuildable_dir_name(name):
                        kept_dirs.append(name)
                dirs[:] = kept_dirs
                for name in files:
                    child = root_path / name
                    child_relative = child.relative_to(repo).as_posix()
                    child_info = child.lstat()
                    if stat.S_ISLNK(child_info.st_mode):
                        reasons.add(f"ignored symlink: {child_relative}")
                    elif _rebuildable_file_name(name):
                        continue
                    else:
                        add_file(child_relative, child_info)
        else:
            if _rebuildable_file_name(relative_path.name):
                continue
            add_file(relative_path.as_posix(), info)
    for relative, size in found.items():
        if size > IGNORED_MAX_FILE_BYTES:
            reasons.add(f"ignored file over 50 MiB: {relative}")
    if sum(found.values()) > IGNORED_MAX_TOTAL_BYTES:
        reasons.add("ignored files over 100 MiB")
    if reasons:
        return [], sorted(reasons)
    return [
        {"path": relative, "size": found[relative], "sha256": sha(repo / relative)}
        for relative in sorted(found)
    ], []


def recent_file(repo: Path) -> bool:
    cutoff = time.time() - 48 * 3600

    def onerror(error: OSError) -> None:
        raise error

    for root, dirs, files in os.walk(repo, followlinks=False, onerror=onerror):
        dirs[:] = [name for name in dirs if name != ".git"]
        for name in files:
            if name != ".git" and (Path(root) / name).lstat().st_mtime >= cutoff:
                return True
    return False


def _worktree_open_identity(repo: Path) -> tuple[Path, tuple[int, int]]:
    if repo.is_symlink():
        raise RuntimeError("worktree path is a symlink")
    try:
        root = repo.resolve(strict=True)
        info = root.stat()
    except OSError as exc:
        raise RuntimeError("cannot resolve worktree for process check") from exc
    if not root.is_dir() or not stat.S_ISDIR(info.st_mode):
        raise RuntimeError("worktree path is not a stable directory")
    return root, (info.st_dev, info.st_ino)


def is_open(
    repo: Path,
    *,
    runner: msa_stale_clones.LsofExecutor | None = None,
    sentinel_directory: Path | None = None,
) -> bool:
    """Return True for a detected open handle, False only for verified clear, else raise.

    A no-match result requires a complete, warning-free per-user listing with
    a visible positive-control sentinel. Partial process visibility cannot
    authorize preserving/removing a dirty worktree.
    """
    root, identity = _worktree_open_identity(repo)
    directory = sentinel_directory or Path(tempfile.gettempdir())
    observed, detail = msa_stale_clones.lsof_status(
        [repo], directory, executor=runner, match_descendants=True
    )[repo]
    if _worktree_open_identity(repo) != (root, identity):
        raise RuntimeError("worktree path changed during open-file check; state is unknown")
    if observed is None:
        raise RuntimeError(f"cannot verify open files: {detail or 'process state is unknown'}")
    return observed


def du_size(repo: Path) -> int:
    result = subprocess.run(["du", "-sk", str(repo)], capture_output=True, check=False)
    if result.returncode != 0:
        raise RuntimeError("du failed")
    fields = result.stdout.split(maxsplit=1)
    if not fields:
        raise RuntimeError("du returned no size")
    return int(fields[0]) * 1024


def busy_branches(root: Path) -> set[str]:
    branches: set[str] = set()
    now = dt.datetime.now(TAIPEI).date()
    for offset in (0, 1):
        day = now - dt.timedelta(days=offset)
        for dirname in (f"run-guard-{day:%Y%m%d}", f"run-guard-{day:%Y-%m-%d}"):
            directory = root / dirname
            if not directory.exists():
                continue
            for owner in directory.glob("*/owner.json"):
                value: object = json.loads(owner.read_text(encoding="utf-8"))
                if not isinstance(value, dict):
                    raise ValueError(f"invalid guard: {owner}")
                branch: object = cast(dict[str, object], value).get("branch")
                if isinstance(branch, str):
                    branches.add(branch)
    return branches


class ReviewManager(msa_delete.DeleteManager):
    """Reuse all deletion protections while separately checking saved Git state."""

    def __init__(self, runtime: msa_delete.Runtime, protections: msa_delete.ProtectionSnapshot):
        super().__init__(runtime)
        self.protections = protections
        self.current: list[msa_delete.Worktree] = []

    def _collect_protections(self, target: Path | None = None) -> msa_delete.ProtectionSnapshot:
        return dataclasses.replace(
            self.protections,
            worktrees=[
                dataclasses.replace(w, dirty=False, unpushed=False, ignored_artifacts=())
                for w in self.current
            ],
        )


class CachedDeleteManager(msa_delete.DeleteManager):
    """Keep one worktree-list result for a salvage verification round."""

    def __init__(self, runtime: msa_delete.Runtime) -> None:
        super().__init__(runtime)
        self._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]

    def registration_snapshot(self) -> tuple[list[Path], dict[Path, str]]:
        raw = git(
            self.runtime.repo,
            "worktree",
            "list",
            "--porcelain",
            "-z",
        )
        records = parse_worktree_records(raw)
        self._batch_worktree_entries = _worktree_entries_from_porcelain(
            raw
        )  # pyright: ignore[reportPrivateUsage]
        trees = [path for path, _reason in records]
        locked = {path: reason for path, reason in records if reason is not None}
        if not trees:
            raise RuntimeError("no worktrees")
        return trees, locked

    def refresh_registration(self) -> tuple[list[Path], dict[Path, str]]:
        self._reset_batch_snapshot()  # pyright: ignore[reportPrivateUsage]
        self._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]
        return self.registration_snapshot()


class ProtectionDiscovery(msa_delete.DeleteManager):
    """Load shared protections without inspecting any actual worktree contents."""

    def _worktree_states(self, target: Path) -> list[msa_delete.Worktree]:
        return [msa_delete.Worktree(target, "", None, False, False)]


def parse_worktree_records(data: bytes) -> list[tuple[Path, str | None]]:
    """Parse NUL-delimited porcelain worktree records and their lock reasons."""
    records: list[tuple[Path, str | None]] = []
    current_path: Path | None = None
    current_lock: str | None = None

    def finish() -> None:
        nonlocal current_path, current_lock
        if current_path is not None:
            records.append((current_path, current_lock))
        current_path = None
        current_lock = None

    for item in data.split(b"\0"):
        if not item:
            finish()
        elif item.startswith(b"worktree "):
            finish()
            current_path = Path(os.fsdecode(item[len(b"worktree ") :]))
        elif item == b"locked" or item.startswith(b"locked "):
            if current_path is None:
                raise RuntimeError("worktree lock appears before a worktree path")
            if current_lock is not None:
                raise RuntimeError("duplicate worktree lock record")
            current_lock = (
                os.fsdecode(item[len(b"locked ") :]) if item.startswith(b"locked ") else ""
            )
    finish()
    return records


def _worktree_entries_from_porcelain(data: bytes) -> list[dict[str, str]]:
    entries: list[dict[str, str]] = []
    current: dict[str, str] = {}

    def finish() -> None:
        nonlocal current
        if current:
            entries.append(current)
        current = {}

    for item in data.split(b"\0"):
        if not item:
            finish()
            continue
        key, separator, value = item.partition(b" ")
        if key == b"locked" and not separator:
            current["locked"] = ""
        elif separator:
            current[os.fsdecode(key)] = os.fsdecode(value)
    finish()
    return entries


def worktree_locks(repo: Path) -> dict[Path, str]:
    return {
        path: lock_reason
        for path, lock_reason in parse_worktree_records(
            git(repo, "worktree", "list", "--porcelain", "-z")
        )
        if lock_reason is not None
    }


def worktrees(repo: Path) -> list[Path]:
    return [
        path
        for path, _lock_reason in parse_worktree_records(
            git(repo, "worktree", "list", "--porcelain", "-z")
        )
    ]


class ReviewRound:
    """Share recent-conversation and worktree-list scans across one assessment round."""

    def __init__(
        self,
        runtime: msa_delete.Runtime,
        conversation_targets: Collection[str | Path] | None = None,
    ) -> None:
        self.runtime = runtime
        self.source = runtime.main_checkout or runtime.repo
        self.original = CachedDeleteManager(runtime)
        self.trees, self.locked = self.original.registration_snapshot()
        self.aliases = self._aliases()
        self.roots = candidate_roots(runtime)
        first = next((tree for tree in self.trees if tree != self.source), None)
        if first is None:
            raise RuntimeError("no secondary worktrees to inspect")
        self.protections = ProtectionDiscovery(runtime)._collect_protections(  # pyright: ignore[reportPrivateUsage]
            first
        )
        if self.protections.errors or self.protections.gh_error:
            raise RuntimeError(
                f"protection checks failed: {self.protections.errors} {self.protections.gh_error}"
            )
        self.protected_paths = msa_delete.prepare_protected_paths(self.protections)
        self.reviewer = ReviewManager(runtime, self.protections)
        self.busy = busy_branches(self.source / ".task-data/_scratch")
        targets = conversation_targets
        self.conversation_targets = {
            str(Path(path).expanduser()) for path in (targets or self.trees)
        }
        self.conversation_scanned_at = 0.0
        self.refresh_conversations()

    def _aliases(self) -> dict[Path, set[Path]]:
        return {
            tree: msa_delete._path_aliases(tree)  # pyright: ignore[reportPrivateUsage]
            for tree in self.trees
            if tree != self.source
        }

    def refresh_conversations(self) -> None:
        self.reviewer.prepare_recent_conversation_paths(
            self.conversation_targets,
            now_ns=time.time_ns(),
            refresh=True,
        )
        if self.reviewer.recent_conversation_error:
            raise RuntimeError(
                "recent conversation scan failed: " + self.reviewer.recent_conversation_error
            )
        self.conversation_scanned_at = time.monotonic()

    def ensure_recent_conversations(self, targets: Collection[str | Path]) -> None:
        target_paths = {str(Path(path).expanduser()) for path in targets}
        new_targets = target_paths - self.conversation_targets
        self.conversation_targets.update(target_paths)
        if new_targets or time.monotonic() - self.conversation_scanned_at >= (
            msa_delete.PROTECTION_SNAPSHOT_MAX_AGE_SECONDS
        ):
            self.refresh_conversations()

    def refresh_registration(self) -> None:
        self.trees, self.locked = self.original.refresh_registration()
        self.aliases = self._aliases()


class PreviewResult(dict[str, Any]):
    """Public preview data with its internal verification round attached."""

    def __init__(self, value: dict[str, Any], review_round: ReviewRound) -> None:
        super().__init__(value)
        self.review_round = review_round


def candidate_roots(runtime: msa_delete.Runtime) -> tuple[Path, ...]:
    source = runtime.main_checkout or runtime.repo
    return (
        runtime.home / ".codex/worktrees",
        source.parent / ".task-worktrees",
        source / ".task-worktrees",
        source / ".worktrees",
        source.parent / ".worktrees",
        source / ".claude/worktrees",
        source / ".fable/worktrees",
        source / "build",
        source / ".task-data",
        source.parent / ".task-data",
    )


def assess_worktree(
    runtime: msa_delete.Runtime,
    tree: Path,
    *,
    source: Path,
    trees: list[Path],
    aliases: dict[Path, set[Path]],
    protections: msa_delete.ProtectionSnapshot,
    protected_paths: list[tuple[msa_delete.ProtectedPath, set[Path]]],
    busy: set[str],
    roots: tuple[Path, ...],
    original: msa_delete.DeleteManager,
    reviewer: ReviewManager,
) -> tuple[dict[str, Any] | None, list[str] | None]:
    """Assess one worktree, returning its candidate or its retention reasons."""
    if tree == source or not any(tree.is_relative_to(root) for root in roots):
        return None, None
    if tree not in trees or tree not in aliases:
        return None, ["worktree unavailable"]

    protected = msa_delete.protected_overlap(tree, protections, protected_paths)
    if protected is not None:
        return None, [f"msa_delete: protected: {protected.source}"]

    tree_aliases = aliases[tree]
    if any(
        msa_delete._paths_overlap(left, right)  # pyright: ignore[reportPrivateUsage]
        for other in trees
        if other != source and other != tree
        for left in tree_aliases
        for right in aliases[other]
    ):
        return None, ["overlaps another registered worktree"]

    if not tree.is_dir():
        return None, ["worktree unavailable"]

    states = original._worktree_states(tree)  # pyright: ignore[reportPrivateUsage]
    state = next((item for item in states if item.path == tree), None)
    if state is None or state.state_error:
        raise RuntimeError("cannot determine worktree state")
    not_main = not git_ok(tree, "merge-base", "--is-ancestor", "HEAD", "origin/main")
    if not (state.dirty or state.unpushed or not_main or state.ignored_artifacts):
        return None, None

    # A recent file is sufficient to retain the whole worktree. Check before
    # invoking the more expensive full recent-use assessment.
    if recent_file(tree):
        return None, ["file modified within 48 hours"]

    reviewer.current = states
    reasons: list[str] = []
    ignored_files: list[dict[str, Any]] = []
    if state.ignored_artifacts:
        ignored_files, ignored_reasons = plan_ignored(tree, state.ignored_artifacts)
        reasons.extend(ignored_reasons)
    decision = reviewer.evaluate(str(tree))
    if not decision.allowed:
        nested_invalid = _nested_invalid_gitfile_reason(tree, decision.reason)
        if nested_invalid is not None:
            return None, [f"{UNSUPPORTED_REASON_PREFIX}{nested_invalid}"]
        if "無法" in decision.reason:
            raise RuntimeError(f"worktree safety scan failed for {tree}: {decision.reason}")
        reasons.append(f"msa_delete: {decision.reason}")
    if state.branch in busy:
        reasons.append("recent run guard")
    if is_open(tree):
        reasons.append("open files")
    untracked = names(git(tree, "ls-files", "--others", "--exclude-standard", "-z"))
    total = 0
    for name in untracked:
        target = tree / name
        info = target.lstat()
        if stat.S_ISREG(info.st_mode):
            total += info.st_size
            if info.st_size > 50 * 1024**2:
                reasons.append("untracked file over 50 MiB")
    if total > 200 * 1024**2:
        reasons.append("untracked files over 200 MiB")
    ignored = names(
        git(
            tree,
            "ls-files",
            "--others",
            "--ignored",
            "--exclude-standard",
            "-z",
        )
    )
    if reasons:
        return None, sorted(set(reasons))

    try:
        snap = snapshot(tree)
    except UnsupportedWorktreeContentError as exc:
        return None, [f"{UNSUPPORTED_REASON_PREFIX}{exc}"]
    size = du_size(tree)
    if size >= GIB:
        return None, ["worktree exceeds 1 GiB; not saved"]
    candidate: dict[str, Any] = {
        "path": str(tree),
        "snapshot": snap,
        "size": size,
        "ignored_count": len(ignored),
    }
    if ignored_files:
        candidate["ignored_files"] = ignored_files
    return candidate, None


def _most_specific_root(path: Path, roots: tuple[Path, ...]) -> Path | None:
    matches = [root for root in roots if path.is_relative_to(root)]
    return max(matches, key=lambda root: (len(root.parts), len(str(root))), default=None)


def preview(
    runtime: msa_delete.Runtime,
    only_paths: Collection[str | Path] | None = None,
    *,
    review_round: ReviewRound | None = None,
) -> dict[str, Any]:
    """Assess every candidate worktree, or only explicitly requested paths."""
    source = runtime.main_checkout or runtime.repo
    requested = (
        None if only_paths is None else list(dict.fromkeys(Path(path) for path in only_paths))
    )
    if requested == []:
        print(
            "核對完成: 保留 0 個, 可保存 0 個, 不支援 0 個 (不支援已計入保留); 耗時 0 秒",
            file=sys.stderr,
            flush=True,
        )
        return {
            "observed_at": dt.datetime.now(TAIPEI).isoformat(),
            "candidates": [],
            "kept": {},
            "root_summary": [
                {"root": str(root), "registered": 0, "candidates": 0, "kept": 0}
                for root in candidate_roots(runtime)
            ],
        }
    round_context = review_round or ReviewRound(runtime, requested)
    trees = round_context.trees
    locked = round_context.locked
    original = round_context.original
    protections = round_context.protections
    protected_paths = round_context.protected_paths
    reviewer = round_context.reviewer
    busy = round_context.busy
    kept: dict[str, list[str]] = {}
    candidates: list[dict[str, Any]] = []
    aliases = round_context.aliases
    roots = round_context.roots
    targets = trees if requested is None else requested
    scan_started_at = time.perf_counter()
    for index, tree in enumerate(targets, start=1):
        round_context.ensure_recent_conversations(targets[index - 1 :])
        remaining = _estimated_remaining_seconds(scan_started_at, index - 1, len(targets))
        eta = "待首項完成" if remaining is None else _duration_text(remaining)
        print(
            f"重新核對 {index}/{len(targets)} 開始; 預估剩餘 {eta}",
            file=sys.stderr,
            flush=True,
        )
        if requested is not None and (
            tree == source
            or tree not in trees
            or not any(tree.is_relative_to(root) for root in roots)
        ):
            kept[str(tree)] = ["worktree unavailable"]
            continue
        if tree in locked:
            kept[str(tree)] = [f"{LOCKED_REASON_PREFIX}{locked[tree]}"]
            continue
        try:
            candidate, reasons = assess_worktree(
                runtime,
                tree,
                source=source,
                trees=trees,
                aliases=aliases,
                protections=protections,
                protected_paths=protected_paths,
                busy=busy,
                roots=roots,
                original=original,
                reviewer=reviewer,
            )
            if reasons:
                kept[str(tree)] = reasons
            if candidate is not None:
                candidates.append(candidate)
        except UnsupportedWorktreeContentError as exc:
            kept[str(tree)] = [f"{UNSUPPORTED_REASON_PREFIX}{exc}"]
        except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
            raise RuntimeError(f"worktree assessment failed for {tree}: {exc}") from exc
        completed = index
        remaining = _estimated_remaining_seconds(scan_started_at, completed, len(targets))
        eta = "待首項完成" if remaining is None else _duration_text(remaining)
        print(
            f"重新核對 {index}/{len(targets)} 完成; 預估剩餘 {eta}",
            file=sys.stderr,
            flush=True,
        )
    counts = {root: {"candidates": 0, "kept": 0} for root in roots}
    for item in candidates:
        root = _most_specific_root(Path(item["path"]), roots)
        if root is not None:
            counts[root]["candidates"] += 1
    for path in kept:
        root = _most_specific_root(Path(path), roots)
        if root is not None:
            counts[root]["kept"] += 1
    root_summary = [
        {
            "root": str(root),
            "registered": values["candidates"] + values["kept"],
            "candidates": values["candidates"],
            "kept": values["kept"],
        }
        for root, values in counts.items()
    ]
    unsupported_count = count_unsupported(kept)
    elapsed = max(0.0, time.perf_counter() - scan_started_at)
    print(
        f"核對完成: 保留 {len(kept)} 個, 可保存 {len(candidates)} 個, "
        f"不支援 {unsupported_count} 個 (不支援已計入保留); 耗時 {_duration_text(elapsed)}",
        file=sys.stderr,
        flush=True,
    )
    return PreviewResult(
        {
            "observed_at": dt.datetime.now(TAIPEI).isoformat(),
            "candidates": candidates,
            "kept": kept,
            "root_summary": root_summary,
        },
        round_context,
    )


class Budget:
    def __init__(self, limit: int = MAX_BATCH_BYTES):
        self.limit = limit
        self.total = 0

    def add(self, amount: int) -> None:
        if self.total + amount > self.limit:
            raise RuntimeError("1 GiB save limit reached; no further data written")
        self.total += amount


class BudgetWriter:
    def __init__(self, target: Path, budget: Budget):
        self.file = target.open("xb")
        self.budget = budget

    def write(self, data: bytes) -> int:
        self.budget.add(len(data))
        return self.file.write(data)

    def flush(self) -> None:
        self.file.flush()

    def tell(self) -> int:
        return self.file.tell()

    def close(self) -> None:
        self.file.close()


def stream_git(repo: Path, args: list[str], target: Path, budget: Budget) -> None:
    writer = BudgetWriter(target, budget)
    command = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", "-C", str(repo), *args]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    try:
        assert process.stdout is not None
        while chunk := process.stdout.read(1024 * 1024):
            writer.write(chunk)
        if process.wait() != 0:
            raise RuntimeError(f"git {args[0]} failed")
    except BaseException:
        process.kill()
        process.wait()
        raise
    finally:
        if process.stdout is not None:
            process.stdout.close()
        writer.close()


def write_json(target: Path, value: object, budget: Budget) -> None:
    data = (json.dumps(value, ensure_ascii=True, sort_keys=True, indent=2) + "\n").encode()
    writer = BudgetWriter(target, budget)
    try:
        writer.write(data)
    finally:
        writer.close()


def verify_ignored_archive(archive_path: Path, expected: list[dict[str, Any]]) -> None:
    """Check the archive holds exactly the listed files with the recorded hashes."""
    wanted = {entry["path"]: entry for entry in expected}
    seen: set[str] = set()
    with tarfile.open(archive_path, mode="r:gz") as archive:
        for member in archive:
            relative = Path(member.name)
            if relative.is_absolute() or ".." in relative.parts or not relative.parts:
                raise RuntimeError("unsafe ignored archive path")
            if not member.isfile() or member.name not in wanted or member.name in seen:
                raise RuntimeError(f"unexpected ignored archive entry: {member.name}")
            source = archive.extractfile(member)
            if source is None:
                raise RuntimeError(f"unreadable ignored archive entry: {member.name}")
            digest = hashlib.sha256()
            size = 0
            while chunk := source.read(1024 * 1024):
                digest.update(chunk)
                size += len(chunk)
            entry = wanted[member.name]
            if digest.hexdigest() != entry["sha256"] or size != entry["size"]:
                raise RuntimeError(f"ignored archive hash mismatch: {member.name}")
            seen.add(member.name)
    if seen != set(wanted):
        raise RuntimeError("ignored archive is missing files")


def prepare_one(item: dict[str, Any], directory: Path, budget: Budget) -> dict[str, Any]:
    tree = Path(item["path"])
    before = snapshot(tree)
    if before != item["snapshot"]:
        raise RuntimeError(f"changed since preview: {tree}")
    directory.mkdir()
    main_head = git(tree, "rev-parse", "origin/main").decode().strip()
    merge_base = git(tree, "merge-base", "HEAD", "origin/main").decode().strip()
    upstream_result = subprocess.run(
        [
            "git",
            "-C",
            str(tree),
            "rev-parse",
            "--abbrev-ref",
            "--symbolic-full-name",
            "@{upstream}",
        ],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        check=False,
    )
    upstream = upstream_result.stdout.decode().strip() if upstream_result.returncode == 0 else None
    bundle = not git_ok(tree, "merge-base", "--is-ancestor", "HEAD", "origin/main")
    if bundle:
        stream_git(
            tree,
            ["bundle", "create", "-", "HEAD", "^origin/main"],
            directory / "commits.bundle",
            budget,
        )
        git(tree, "bundle", "verify", str(directory / "commits.bundle"))
    diff_args = ["diff", "--binary", "--no-ext-diff", "--no-textconv", "--no-renames"]
    stream_git(tree, [*diff_args, "HEAD"], directory / "tracked.patch", budget)
    stream_git(tree, [*diff_args, "--cached", "HEAD"], directory / "index.patch", budget)
    stream_git(tree, diff_args, directory / "unstaged.patch", budget)
    temporary_index = directory / "verify.index"
    env = os.environ.copy()
    env["GIT_INDEX_FILE"] = str(temporary_index)
    estimated_index_limit = 2 * len(git(tree, "ls-files", "--stage", "-z")) + 8192
    if budget.total + estimated_index_limit > budget.limit:
        raise RuntimeError("1 GiB save limit reached before index verification")
    git(tree, "read-tree", "HEAD", env=env)
    for filename in ("tracked.patch",):
        patch = directory / filename
        if patch.stat().st_size:
            git(tree, "apply", "--cached", "--check", "--binary", str(patch), env=env)
    # Independently verify that both index and worktree patches can be replayed in order.
    for filename in ("index.patch", "unstaged.patch"):
        patch = directory / filename
        if patch.stat().st_size:
            git(tree, "apply", "--cached", "--check", "--binary", str(patch), env=env)
            git(tree, "apply", "--cached", "--binary", str(patch), env=env)
        if filename == "index.patch":
            restored_index = hashlib.sha256(
                git(tree, "ls-files", "--stage", "-z", env=env)
            ).hexdigest()
            if restored_index != before["index_sha256"]:
                raise RuntimeError("index patch does not preserve the original index")
    budget.add(temporary_index.stat().st_size)
    writer = BudgetWriter(directory / "untracked.tar.gz", budget)
    try:
        with tarfile.open(fileobj=cast(Any, writer), mode="w|gz", dereference=False) as archive:
            for name in before["untracked"]:
                archive.add(tree / name, arcname=name, recursive=False)
    finally:
        writer.close()
    ignored_files = cast(list[dict[str, Any]], item.get("ignored_files") or [])
    if ignored_files:
        writer = BudgetWriter(directory / IGNORED_ARCHIVE, budget)
        try:
            with tarfile.open(fileobj=cast(Any, writer), mode="w|gz", dereference=False) as archive:
                for entry in ignored_files:
                    archive.add(tree / entry["path"], arcname=entry["path"], recursive=False)
        finally:
            writer.close()
        verify_ignored_archive(directory / IGNORED_ARCHIVE, ignored_files)
    if snapshot(tree) != before:
        raise RuntimeError(f"changed during save: {tree}")
    if ignored_files:
        current_files, current_reasons = plan_ignored(
            tree, tuple(f"!! {entry['path']}" for entry in ignored_files)
        )
        if current_reasons or current_files != ignored_files:
            raise RuntimeError(f"ignored files changed during save: {tree}")
    artifacts = {entry.name: sha(entry) for entry in sorted(directory.iterdir()) if entry.is_file()}
    meta: dict[str, Any] = {
        "format": 1,
        "path": str(tree),
        "snapshot": before,
        "upstream": upstream,
        "merge_base": merge_base,
        "origin_main": main_head,
        "du_bytes": item["size"],
        "ignored_count": item["ignored_count"],
        "ignored_files": ignored_files,
        "created_at": dt.datetime.now(TAIPEI).isoformat(),
        "artifacts": artifacts,
    }
    write_json(directory / "meta.json", meta, budget)
    return {
        "path": str(tree),
        "directory": str(directory),
        "meta_sha256": sha(directory / "meta.json"),
    }


def prepare(runtime: msa_delete.Runtime, root: Path) -> dict[str, Any]:
    assessment = preview(runtime)
    if root.is_symlink():
        raise RuntimeError("salvage root must not be a symlink")
    root.mkdir(parents=True, exist_ok=True)
    batch_id = (
        dt.datetime.now(TAIPEI).strftime("%H%M%S") + "-" + secrets.token_hex(4).replace("b", "g")
    )
    manifest_path = root / f"manifest-{batch_id}.json"
    prepared: list[dict[str, Any]] = []
    saved_bytes = 0
    reusable: dict[str, list[tuple[Path, dict[str, Any]]]] = {}
    for meta_path in sorted(root.glob("batch-*/tree-*/meta.json")):
        directory = meta_path.parent
        if directory.is_symlink() or directory.parent.is_symlink():
            continue
        try:
            meta = read_meta(directory)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            continue
        saved_path = meta.get("path")
        if isinstance(saved_path, str):
            reusable.setdefault(saved_path, []).append((directory, meta))
    for index, item in enumerate(assessment["candidates"], start=1):
        identifier = hashlib.sha256(os.fsencode(item["path"])).hexdigest()[:16].replace("b", "g")
        main_head = git(Path(item["path"]), "rev-parse", "origin/main").decode().strip()
        record: dict[str, Any] | None = None
        for directory, meta in reusable.get(item["path"], []):
            try:
                artifacts = meta.get("artifacts")
                if (
                    meta.get("path") != item["path"]
                    or meta.get("snapshot") != item["snapshot"]
                    or meta.get("du_bytes") != item["size"]
                    or not isinstance(meta.get("origin_main"), str)
                    or not git_ok(
                        Path(item["path"]),
                        "merge-base",
                        "--is-ancestor",
                        cast(str, meta.get("origin_main")),
                        main_head,
                    )
                    or _json_roundtrip(meta.get("ignored_files") or [])
                    != _json_roundtrip(item.get("ignored_files") or [])
                    or not isinstance(artifacts, dict)
                    or not {"tracked.patch", "index.patch", "unstaged.patch", "untracked.tar.gz"}
                    <= artifacts.keys()
                    or (bool(item.get("ignored_files")) and IGNORED_ARCHIVE not in artifacts)
                ):
                    continue
                byte_count = (directory / "meta.json").stat().st_size + sum(
                    (directory / name).stat().st_size for name in cast(dict[str, str], artifacts)
                )
                record = {
                    "path": item["path"],
                    "directory": str(directory),
                    "meta_sha256": sha(directory / "meta.json"),
                    "saved_bytes": byte_count,
                }
                break
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                continue
        if record is not None:
            prepared.append(record)
            saved_bytes += record["saved_bytes"]
            continue
        batch_root = root / f"batch-{index:03d}-{batch_id}"
        batch_root.mkdir()
        budget = Budget()
        record = prepare_one(item, batch_root / f"tree-{identifier}", budget)
        record["saved_bytes"] = budget.total
        prepared.append(record)
        saved_bytes += budget.total
    manifest = {
        "format": 1,
        "manifest": str(manifest_path),
        "created_at": dt.datetime.now(TAIPEI).isoformat(),
        "candidates": prepared,
        "kept": assessment["kept"],
        "saved_bytes": saved_bytes,
    }
    write_json(manifest_path, manifest, Budget())
    return manifest


def read_meta(directory: Path) -> dict[str, Any]:
    if directory.is_symlink() or (directory / "meta.json").is_symlink():
        raise RuntimeError("salvage metadata must not be a symlink")
    meta: dict[str, Any] = json.loads((directory / "meta.json").read_text(encoding="utf-8"))
    if meta.get("format") != 1 or not isinstance(meta.get("artifacts"), dict):
        raise RuntimeError("invalid metadata")
    for name, expected in meta["artifacts"].items():
        if not isinstance(name, str) or Path(name).name != name or not isinstance(expected, str):
            raise RuntimeError("invalid artifact entry")
        artifact = directory / name
        if artifact.is_symlink() or sha(artifact) != expected:
            raise RuntimeError(f"artifact hash mismatch: {artifact}")
    return meta


@dataclasses.dataclass(frozen=True)
class BatchAssessment:
    executable: list[dict[str, Any]]
    skipped: list[dict[str, Any]]
    new_candidates: list[dict[str, Any]]
    executable_bytes: int
    skipped_bytes: int
    skipped_unknown_sizes: int
    new_candidate_bytes: int
    # True means unlisted worktrees were not scanned for new_candidates.
    manifest_scoped: bool = False
    review_round: ReviewRound | None = dataclasses.field(default=None, repr=False, compare=False)


def _safe_saved_directory(root: Path, row: dict[str, Any]) -> Path | None:
    value = row.get("directory")
    if not isinstance(value, str):
        return None
    directory = Path(value)
    try:
        resolved_root = root.resolve()
        resolved_directory = directory.resolve()
        if (
            directory.is_symlink()
            or not directory.is_dir()
            or resolved_directory == resolved_root
            or not resolved_directory.is_relative_to(resolved_root)
        ):
            return None
    except (OSError, RuntimeError):
        return None
    return directory


def _recorded_size(directory: Path | None) -> int | None:
    if directory is None:
        return None
    meta_path = directory / "meta.json"
    try:
        info = meta_path.lstat()
        if not stat.S_ISREG(info.st_mode):
            return None
        raw: object = json.loads(meta_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(raw, dict):
        return None
    size = cast(dict[str, Any], raw).get("du_bytes")
    return size if isinstance(size, int) and size >= 0 else None


def _json_roundtrip(value: Any) -> Any:
    return json.loads(json.dumps(value))


def assess_batch(
    runtime: msa_delete.Runtime,
    manifest_path: Path,
    *,
    scope_to_manifest: bool = False,
) -> BatchAssessment:
    """Classify manifest rows; optionally leave unlisted worktrees unscanned."""
    if manifest_path.is_dir():
        manifest_path = manifest_path / "manifest.json"
    root = manifest_path.parent
    manifest_value: object = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest_value, dict):
        raise RuntimeError("invalid manifest")
    manifest = cast(dict[str, Any], manifest_value)
    candidate_value: Any = manifest.get("candidates")
    if manifest.get("format") != 1 or not isinstance(candidate_value, list):
        raise RuntimeError("invalid manifest")
    prepared: list[dict[str, Any]] = []
    for row_value in cast(list[object], candidate_value):
        if not isinstance(row_value, dict):
            raise RuntimeError("invalid manifest candidate")
        row = cast(dict[str, Any], row_value)
        if not isinstance(row.get("path"), str):
            raise RuntimeError("invalid manifest candidate")
        prepared.append(row)
    prepared_paths = [row["path"] for row in prepared]
    if len(prepared_paths) != len(set(prepared_paths)):
        raise RuntimeError("duplicate candidate path in manifest")

    assessed = (
        preview(runtime, only_paths=prepared_paths)
        if scope_to_manifest
        else preview(runtime)
    )
    round_context = assessed.review_round if isinstance(assessed, PreviewResult) else None
    current: dict[str, dict[str, Any]] = {}
    current_rows = cast(list[dict[str, Any]], assessed["candidates"])
    for item in current_rows:
        path_value = item.get("path")
        if isinstance(path_value, str):
            current[path_value] = item
    executable: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    executable_bytes = 0
    skipped_bytes = 0
    skipped_unknown_sizes = 0

    def skip(row: dict[str, Any], reason: str, size: int | None) -> None:
        nonlocal skipped_bytes, skipped_unknown_sizes
        skipped.append({"path": row["path"], "reason": reason, "estimated_bytes": size})
        if size is None:
            skipped_unknown_sizes += 1
        else:
            skipped_bytes += size

    for row in prepared:
        path = row["path"]
        directory = _safe_saved_directory(root, row)
        item = current.get(path)
        if item is None:
            is_unregistered_removed = (
                round_context is not None
                and Path(path) not in round_context.trees
                and not os.path.lexists(path)
            )
            reason = "先前已移除" if is_unregistered_removed else "不再是候選"
            kept_value: object = assessed.get("kept")
            if isinstance(kept_value, dict):
                kept_mapping = cast(dict[str, object], kept_value)
                kept_reasons_value = kept_mapping.get(path)
                if isinstance(kept_reasons_value, list):
                    special_reason = next(
                        (
                            entry
                            for entry in cast(list[object], kept_reasons_value)
                            if isinstance(entry, str)
                            and entry.startswith((LOCKED_REASON_PREFIX, UNSUPPORTED_REASON_PREFIX))
                        ),
                        None,
                    )
                    if special_reason is not None:
                        reason = special_reason
            skip(row, reason, _recorded_size(directory))
            continue
        candidate_size = item.get("size")
        estimated_size = (
            candidate_size
            if isinstance(candidate_size, int) and candidate_size >= 0
            else _recorded_size(directory)
        )
        if directory is None:
            skip(row, "狀態已改變: 保存目錄不合法", estimated_size)
            continue
        meta_path = directory / "meta.json"
        try:
            meta_info = meta_path.lstat()
            if not stat.S_ISREG(meta_info.st_mode) or sha(meta_path) != row.get("meta_sha256"):
                skip(row, "狀態已改變: meta 雜湊不符", estimated_size)
                continue
            raw_meta: object = json.loads(meta_path.read_text(encoding="utf-8"))
        except FileNotFoundError:
            skip(row, "狀態已改變: meta 遺失", estimated_size)
            continue
        except (OSError, ValueError):
            skip(row, "狀態已改變: meta 無法讀取", estimated_size)
            continue

        if not isinstance(raw_meta, dict):
            skip(row, "狀態已改變: meta 格式不符", estimated_size)
            continue
        meta_value = cast(dict[str, Any], raw_meta)
        artifacts_value = meta_value.get("artifacts")
        required = {"tracked.patch", "index.patch", "unstaged.patch", "untracked.tar.gz"}
        if not isinstance(artifacts_value, dict):
            skip(row, "成品遺失: 必要 patch 不完整", estimated_size)
            continue
        artifacts = cast(dict[str, Any], artifacts_value)
        if not required <= set(artifacts):
            skip(row, "成品遺失: 必要 patch 不完整", estimated_size)
            continue
        saved_ignored: Any = meta_value.get("ignored_files") or []
        if _json_roundtrip(saved_ignored) != _json_roundtrip(item.get("ignored_files") or []):
            skip(row, "狀態已改變: 忽略檔雜湊不符", estimated_size)
            continue
        if saved_ignored and IGNORED_ARCHIVE not in artifacts:
            skip(row, "成品遺失: 忽略檔打包不完整", estimated_size)
            continue
        missing_artifact = False
        for name in artifacts:
            if Path(name).name != name:
                skip(row, "狀態已改變: 成品路徑不合法", estimated_size)
                missing_artifact = False
                break
            artifact = directory / name
            try:
                artifact_info = artifact.lstat()
            except FileNotFoundError:
                missing_artifact = True
                break
            except OSError:
                skip(row, "狀態已改變: 成品無法讀取", estimated_size)
                missing_artifact = False
                break
            if not stat.S_ISREG(artifact_info.st_mode):
                skip(row, "狀態已改變: 成品類型不合法", estimated_size)
                missing_artifact = False
                break
        else:
            try:
                meta = read_meta(directory)
            except FileNotFoundError:
                skip(row, "成品遺失", estimated_size)
                continue
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
                skip(row, "狀態已改變: 成品雜湊不符", estimated_size)
                continue
            if meta.get("path") != path or _json_roundtrip(meta.get("snapshot")) != _json_roundtrip(
                item.get("snapshot")
            ):
                skip(row, "狀態已改變: worktree snapshot 不符", estimated_size)
                continue
            if estimated_size is None:
                recorded_size = meta.get("du_bytes")
                if not isinstance(recorded_size, int) or recorded_size < 0:
                    skip(row, "狀態已改變: meta 大小不符", None)
                    continue
                estimated_size = recorded_size
            executable.append(row)
            executable_bytes += estimated_size
            continue
        if missing_artifact:
            skip(row, "成品遺失", estimated_size)

    prepared_set = set(prepared_paths)
    new_candidates: list[dict[str, Any]] = [
        item for path, item in current.items() if path not in prepared_set
    ]
    new_candidate_bytes = 0
    for item in new_candidates:
        size = item.get("size")
        if isinstance(size, int) and size >= 0:
            new_candidate_bytes += size
    return BatchAssessment(
        executable=executable,
        skipped=skipped,
        new_candidates=new_candidates,
        executable_bytes=executable_bytes,
        skipped_bytes=skipped_bytes,
        skipped_unknown_sizes=skipped_unknown_sizes,
        new_candidate_bytes=new_candidate_bytes,
        manifest_scoped=scope_to_manifest,
        review_round=round_context,
    )


def verify_batch(
    runtime: msa_delete.Runtime, manifest_path: Path
) -> tuple[list[dict[str, Any]], int]:
    """Compatibility wrapper returning only the rows that remain executable."""
    assessment = assess_batch(runtime, manifest_path)
    return assessment.executable, assessment.executable_bytes


def print_batch_assessment(assessment: BatchAssessment, phase: str) -> None:
    new_candidate_summary = (
        "新候選未掃描 manifest 以外的 worktree"
        if assessment.manifest_scoped
        else f"新候選 {len(assessment.new_candidates)} 個 / "
        f"{assessment.new_candidate_bytes / GIB:.3f} GiB (需重新 prepare)"
    )
    print(
        f"{phase}: 可執行 {len(assessment.executable)} 個 / "
        f"{assessment.executable_bytes / GIB:.3f} GiB; "
        f"跳過 {len(assessment.skipped)} 個 / {assessment.skipped_bytes / GIB:.3f} GiB "
        f"({assessment.skipped_unknown_sizes} 個大小未知); "
        f"{new_candidate_summary}"
    )
    for row in assessment.skipped:
        size = row["estimated_bytes"]
        size_text = "大小未知" if size is None else f"{size / GIB:.3f} GiB"
        print(f"跳過: {row['path']}; {row['reason']}; {size_text}")
    for row in assessment.new_candidates:
        size = row.get("size")
        size_text = "大小未知" if not isinstance(size, int) else f"{size / GIB:.3f} GiB"
        print(f"需重新 prepare: {row['path']}; {size_text}")


def _estimated_remaining_seconds(started_at: float, completed: int, total: int) -> float | None:
    if completed <= 0:
        return None
    average = max(0.0, time.perf_counter() - started_at) / completed
    return average * max(0, total - completed)


def _duration_text(seconds: float) -> str:
    if seconds < 60:
        return f"{seconds:.0f} 秒"
    return f"{seconds / 60:.1f} 分"


def append_salvage_record(record: dict[str, Any]) -> None:
    log = LOG_ROOT / "salvage.jsonl"
    log_fd = os.open(
        log, os.O_CREAT | os.O_APPEND | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0), 0o600
    )
    with os.fdopen(log_fd, "a", encoding="utf-8") as output:
        output.write(json.dumps(record, ensure_ascii=True) + "\n")
        output.flush()
        os.fsync(output.fileno())


def restore_ignored(archive_path: Path, destination: Path, expected: list[dict[str, Any]]) -> None:
    verify_ignored_archive(archive_path, expected)
    with tarfile.open(archive_path, mode="r:gz") as archive:
        for member in archive.getmembers():
            relative = Path(member.name)
            parent = destination
            for part in relative.parts[:-1]:
                parent = parent / part
                if parent.is_symlink():
                    raise RuntimeError("ignored archive traverses a symlink")
            if os.path.lexists(destination / relative):
                raise RuntimeError("ignored archive would overwrite an existing path")
        archive.extractall(destination, filter="data")
    for entry in expected:
        restored = destination / entry["path"]
        if restored.is_symlink() or not restored.is_file() or sha(restored) != entry["sha256"]:
            raise RuntimeError(f"ignored restore verification failed: {entry['path']}")


def restore(repo: Path, directory: Path, destination: Path) -> None:
    meta = read_meta(directory)
    if destination.exists() or destination.is_symlink():
        raise RuntimeError("restore destination already exists")
    head = meta["snapshot"]["head"]
    bundle = directory / "commits.bundle"
    if "commits.bundle" in meta["artifacts"]:
        git(repo, "bundle", "verify", str(bundle))
        existing = subprocess.run(
            ["git", "-C", str(repo), "cat-file", "-e", f"{head}^{{commit}}"],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
        if existing.returncode != 0:
            git(repo, "bundle", "unbundle", str(bundle))
    git(repo, "worktree", "add", "--detach", str(destination), head)
    index_patch = directory / "index.patch"
    if index_patch.stat().st_size:
        git(destination, "apply", "--index", "--binary", str(index_patch))
    unstaged_patch = directory / "unstaged.patch"
    if unstaged_patch.stat().st_size:
        git(destination, "apply", "--binary", str(unstaged_patch))
    with tarfile.open(directory / "untracked.tar.gz", mode="r:gz") as archive:
        for member in archive.getmembers():
            relative = Path(member.name)
            if relative.is_absolute() or ".." in relative.parts or not relative.parts:
                raise RuntimeError("unsafe archive path")
            if not (member.isfile() or member.issym()):
                raise RuntimeError("unsupported archive entry")
            parent = destination
            for part in relative.parts[:-1]:
                parent = parent / part
                if parent.is_symlink():
                    raise RuntimeError("archive traverses a symlink")
            if os.path.lexists(destination / relative):
                raise RuntimeError("archive would overwrite an existing path")
        # Fully validate all paths and links before extracting.
        archive.extractall(destination, filter="data")
    ignored_files: list[dict[str, Any]] = meta.get("ignored_files") or []
    if ignored_files:
        if IGNORED_ARCHIVE not in meta["artifacts"]:
            raise RuntimeError("ignored archive missing from metadata")
        restore_ignored(directory / IGNORED_ARCHIVE, destination, ignored_files)
    for name, info in meta["snapshot"]["files"].items():
        if info["kind"] == "file":
            os.chmod(destination / name, info["mode"])
    after = snapshot(destination)
    if (
        after["head"] != head
        or after["files"] != meta["snapshot"]["files"]
        or after["index_sha256"] != meta["snapshot"]["index_sha256"]
    ):
        raise RuntimeError("restore verification failed")


def main_is_current(repo: Path) -> None:
    head = git(repo, "rev-parse", "HEAD").decode().strip()
    local = git(repo, "rev-parse", "refs/remotes/origin/main").decode().strip()
    remote = git(repo, "ls-remote", "--exit-code", "origin", "refs/heads/main").decode().split()
    if not remote or head != local or head != remote[0]:
        raise RuntimeError("main checkout is not current with remote origin/main")


def execute(runtime: msa_delete.Runtime, manifest_path: Path) -> int:
    LOG_ROOT.mkdir(parents=True, exist_ok=True)
    if LOG_ROOT.is_symlink() or not LOG_ROOT.is_dir():
        raise RuntimeError("log root must be a real directory")
    fd = os.open(
        LOG_ROOT / "execute.lock", os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0), 0o600
    )
    removed_count = 0
    failed_path: str | None = None
    logged_lock_paths: set[str] = set()

    def log_locked_skip(path: str, lock_reason: str) -> None:
        if path in logged_lock_paths:
            return
        reason = f"{LOCKED_REASON_PREFIX}{lock_reason}"
        append_salvage_record(
            {
                "timestamp": dt.datetime.now(TAIPEI).isoformat(),
                "path": path,
                "result": "skipped_locked",
                "reason": reason,
            }
        )
        logged_lock_paths.add(path)

    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("another execute is running", file=sys.stderr)
            return 3
        if not sys.stdin.isatty():
            raise RuntimeError("owner confirmation requires an interactive terminal")
        source = runtime.main_checkout or runtime.repo
        main_is_current(source)
        before = assess_batch(runtime, manifest_path, scope_to_manifest=True)
        print_batch_assessment(before, "確認前核對")
        for row in before.skipped:
            reason = row.get("reason")
            if isinstance(reason, str) and reason.startswith(LOCKED_REASON_PREFIX):
                log_locked_skip(cast(str, row["path"]), reason.removeprefix(LOCKED_REASON_PREFIX))
        prepared = before.executable
        if not prepared:
            print("沒有可執行項目, 未移除")
            return 1
        save_size = sum(
            p.stat().st_size
            for row in prepared
            for p in Path(row["directory"]).iterdir()
            if p.is_file() and not p.is_symlink()
        )
        if manifest_path.is_file():
            save_size += manifest_path.stat().st_size
        deadline = dt.datetime.now(TAIPEI) + dt.timedelta(minutes=30)
        print(
            f"確認前可執行 {len(prepared)} 個, 預估回收 "
            f"{before.executable_bytes / GIB:.3f} GiB, "
            f"保存 {save_size / 1024**2:.2f} MiB"
        )
        print(f"期限 (台北): {deadline.isoformat(timespec='seconds')}; 輸入 y 才移除:", flush=True)
        answer = msa_delete._read_confirmation(sys.stdin)  # pyright: ignore[reportPrivateUsage]
        if answer is None or answer.strip() != "y" or dt.datetime.now(TAIPEI) > deadline:
            print("未確認, 未移除")
            return 1
        print(f"重新核對 0/{len(prepared)}; 預估剩餘待首項完成", flush=True)
        main_is_current(source)
        after = assess_batch(runtime, manifest_path, scope_to_manifest=True)
        print_batch_assessment(after, "確認後核對")
        for row in after.skipped:
            reason = row.get("reason")
            if isinstance(reason, str) and reason.startswith(LOCKED_REASON_PREFIX):
                log_locked_skip(cast(str, row["path"]), reason.removeprefix(LOCKED_REASON_PREFIX))
        after_rows = [_json_roundtrip(row) for row in after.executable]
        verified = [_json_roundtrip(row) for row in prepared if _json_roundtrip(row) in after_rows]
        print(f"兩次核對皆可執行 {len(verified)} 個, 僅處理交集")
        if not verified:
            print("確認後沒有仍可執行的交集, 未移除")
            return 1
        # Recheck each source and artifact immediately before removal; fail closed.
        final_started_at = time.perf_counter()
        round_context = after.review_round
        for index, row in enumerate(verified, start=1):
            failed_path = cast(str, row["path"])
            directory = Path(row["directory"])
            remaining = _estimated_remaining_seconds(final_started_at, index - 1, len(verified))
            eta = "待首項完成" if remaining is None else _duration_text(remaining)
            print(
                f"重新核對 {index}/{len(verified)}: {failed_path}; 預估剩餘 {eta}",
                flush=True,
            )
            if sha(directory / "meta.json") != row["meta_sha256"]:
                raise RuntimeError("metadata changed")
            meta = read_meta(directory)
            tree = Path(row["path"])
            if snapshot(tree) != meta["snapshot"]:
                raise RuntimeError("worktree changed before removal")
            if round_context is not None:
                round_context.ensure_recent_conversations(
                    [cast(str, candidate_row["path"]) for candidate_row in verified[index - 1 :]]
                )
                trees = round_context.trees
                locked = round_context.locked
                aliases = round_context.aliases
                original = round_context.original
                reviewer = round_context.reviewer
                roots = round_context.roots
            else:
                trees = worktrees(source)
                locked = worktree_locks(source)
                aliases = {
                    item: msa_delete._path_aliases(item)  # pyright: ignore[reportPrivateUsage]
                    for item in trees
                    if item != source
                }
                original = msa_delete.DeleteManager(runtime)
                reviewer = ReviewManager(runtime, msa_delete.ProtectionSnapshot())
                roots = candidate_roots(runtime)
            if tree in locked:
                log_locked_skip(str(tree), locked[tree])
                print(
                    f"重新核對 {index}/{len(verified)} 結果: "
                    f"保留 Git 鎖定工作樹 {tree}; {locked[tree]}",
                    flush=True,
                )
                failed_path = None
                continue
            first = next((item for item in trees if item != source), None)
            if first is None:
                raise RuntimeError("worktree protection changed before removal")
            protections = ProtectionDiscovery(runtime)._collect_protections(first)  # pyright: ignore[reportPrivateUsage]
            if protections.errors or protections.gh_error:
                raise RuntimeError(
                    f"protection checks failed: {protections.errors} {protections.gh_error}"
                )
            protected_paths = msa_delete.prepare_protected_paths(protections)
            busy = busy_branches(source / ".task-data/_scratch")
            reviewer.protections = protections
            try:
                candidate, _reasons = assess_worktree(
                    runtime,
                    tree,
                    source=source,
                    trees=trees,
                    aliases=aliases,
                    protections=protections,
                    protected_paths=protected_paths,
                    busy=busy,
                    roots=roots,
                    original=original,
                    reviewer=reviewer,
                )
            except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                raise RuntimeError("worktree protection changed before removal") from exc
            if candidate is None:
                print(
                    f"重新核對 {index}/{len(verified)} 結果: 保留 {tree}; "
                    "核對條件已改變",
                    flush=True,
                )
                raise RuntimeError("worktree protection changed before removal")
            if _json_roundtrip(candidate.get("ignored_files") or []) != _json_roundtrip(
                meta.get("ignored_files") or []
            ):
                raise RuntimeError("ignored files changed before removal")
            git(source, "worktree", "remove", "--force", str(tree))
            removed_count += 1
            record = {
                "timestamp": dt.datetime.now(TAIPEI).isoformat(),
                "path": str(tree),
                "head": meta["snapshot"]["head"],
                "salvage": str(directory),
                "result": "removed",
            }
            append_salvage_record(record)
            failed_path = None
            remaining = _estimated_remaining_seconds(final_started_at, index, len(verified))
            eta = "完成" if remaining is None else _duration_text(remaining)
            print(
                f"重新核對 {index}/{len(verified)} 結果: 已移除 {tree}; 預估剩餘 {eta}",
                flush=True,
            )
            if round_context is not None:
                round_context.refresh_registration()
        if removed_count:
            git(source, "worktree", "prune")
        return 0
    except BaseException as exc:
        try:
            append_salvage_record(
                {
                    "timestamp": dt.datetime.now(TAIPEI).isoformat(),
                    "event": "EXECUTE_FAILED",
                    "result": "EXECUTE_FAILED",
                    "removed_count": removed_count,
                    "failed_path": failed_path,
                    "error": f"{type(exc).__name__}: {exc}",
                }
            )
        except OSError as log_error:
            print(
                f"ERROR: could not append EXECUTE_FAILED record: {log_error}",
                file=sys.stderr,
            )
        raise
    finally:
        os.close(fd)


def main(argv: list[str] | None = None) -> int:
    version_status = msa_main_freshness.check_official_tool_version(
        "msa_worktree_salvage", argv, tool_path=Path(__file__)
    )
    if version_status:
        return version_status
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "command", choices=["preview", "prepare", "restore"], nargs="?", default="preview"
    )
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--salvage", type=Path)
    parser.add_argument("--to", type=Path)
    args = parser.parse_args(argv)
    runtime = msa_delete.default_runtime()
    try:
        if args.execute:
            if args.command != "preview" or args.salvage is None or args.to is not None:
                parser.error("--execute requires --salvage MANIFEST and no subcommand")
            manifest_path = args.salvage.resolve()
            if not manifest_path.is_relative_to(SALVAGE_ROOT.resolve()):
                raise RuntimeError("salvage manifest must be inside the salvage scratch root")
            return execute(runtime, manifest_path)
        if args.command == "restore":
            if args.salvage is None or args.to is None:
                parser.error("restore requires --salvage and --to")
            salvage_path = args.salvage.resolve()
            destination = args.to.resolve()
            if not salvage_path.is_relative_to(SALVAGE_ROOT.resolve()):
                raise RuntimeError("salvage directory must be inside the salvage scratch root")
            if not destination.is_relative_to(SCRATCH.resolve()):
                raise RuntimeError("restore destination must be inside the project scratch root")
            relative = destination.relative_to(SCRATCH.resolve())
            if any("b649" in part.lower() or part == "LotteryNew" for part in relative.parts):
                raise RuntimeError("restore destination contains a prohibited directory name")
            restore(runtime.main_checkout or runtime.repo, salvage_path, destination)
            print("restore verified")
        elif args.command == "prepare":
            if args.salvage is not None or args.to is not None:
                parser.error("prepare does not accept --salvage or --to")
            root = SALVAGE_ROOT / dt.datetime.now(TAIPEI).strftime("%Y%m%d")
            if SALVAGE_ROOT.is_symlink() or root.is_symlink():
                raise RuntimeError("salvage root must not contain symlinks")
            print(json.dumps(prepare(runtime, root), ensure_ascii=True, indent=2))
        else:
            if args.salvage is not None or args.to is not None:
                parser.error("preview does not accept --salvage or --to")
            print(json.dumps(preview(runtime), ensure_ascii=True, indent=2))
        return 0
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
