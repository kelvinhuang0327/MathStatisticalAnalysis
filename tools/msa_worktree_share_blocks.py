#!/usr/bin/env python3
"""Share identical tracked worktree files with APFS clones.

The default invocation is read-only.  Execution uses clonefile followed by an
atomic name exchange so the original inode remains available until its
contents and metadata have been checked.
"""

# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import ctypes
import dataclasses
import hashlib
import json
import os
import secrets
import shutil
import stat
import subprocess
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any, cast

if __package__:
    from . import msa_delete, msa_main_freshness, msa_worktree_new
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools import msa_delete, msa_main_freshness, msa_worktree_new

GIB = 1024**3
MIB = 1024**2
DEFAULT_MIN_SIZE = 256 * 1024
SHARED_PRIVATE_LIMIT = 64 * 1024
TEMP_PREFIX = ".msa-share-blocks-"
DEFAULT_LOG = (
    msa_delete.CANONICAL_REPO / ".task-data/_scratch/msa-worktree-share-blocks/share-blocks.jsonl"
)
RENAME_SWAP = 0x00000002


@dataclasses.dataclass(frozen=True)
class Worktree:
    path: Path
    branch: str | None
    locked: bool


@dataclasses.dataclass(frozen=True)
class IndexEntry:
    mode: str
    oid: str
    stage: int
    relative: str


@dataclasses.dataclass(frozen=True)
class Fingerprint:
    device: int
    inode: int
    size: int
    mode: int
    mtime_ns: int
    ctime_ns: int
    atime_ns: int
    oid: str

    def unchanged(self, other: Fingerprint) -> bool:
        return (
            self.device,
            self.inode,
            self.size,
            self.mode,
            self.mtime_ns,
            self.ctime_ns,
            self.oid,
        ) == (
            other.device,
            other.inode,
            other.size,
            other.mode,
            other.mtime_ns,
            other.ctime_ns,
            other.oid,
        )


@dataclasses.dataclass(frozen=True)
class Candidate:
    tree: Path
    path: Path
    relative: str
    oid: str
    size: int
    private_bytes: int
    before: Fingerprint
    directory_atime_ns: int
    directory_mtime_ns: int


@dataclasses.dataclass
class Plan:
    trees: list[Worktree]
    registered_trees: int
    candidates: list[Candidate]
    sources: dict[str, Path]
    estimated_bytes: int
    skip_reasons: Counter[str]
    skip_samples: list[tuple[str, str]]
    statuses: dict[Path, bytes]


@dataclasses.dataclass(frozen=True)
class Outcome:
    replaced: int
    skipped: int
    estimated_bytes: int
    df_before: int
    df_after: int
    changed_status: tuple[Path, ...]
    reasons: dict[str, int]


def _git(repo: Path, *args: str, input_bytes: bytes | None = None) -> bytes:
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(repo),
            *args,
        ],
        input=input_bytes,
        capture_output=True,
        env=env,
        check=False,
    )
    if result.returncode != 0:
        detail = result.stderr.decode(errors="replace").strip()
        raise RuntimeError(f"git {args[0]} failed in {repo}: {detail}")
    return result.stdout


def _parse_worktrees(data: bytes) -> list[Worktree]:
    result: list[Worktree] = []
    current: dict[str, str | bool] = {}

    def finish() -> None:
        raw_path = current.get("worktree")
        if isinstance(raw_path, str):
            branch = current.get("branch")
            result.append(
                Worktree(
                    Path(raw_path),
                    branch.removeprefix("refs/heads/") if isinstance(branch, str) else None,
                    bool(current.get("locked", False)),
                )
            )
        current.clear()

    for record in data.split(b"\0"):
        if not record:
            finish()
            continue
        key, separator, value = record.partition(b" ")
        key_text = os.fsdecode(key)
        if key_text == "locked" and not separator:
            current["locked"] = True
        elif separator:
            current[key_text] = os.fsdecode(value)
    finish()
    return result


def _entries(repo: Path) -> list[IndexEntry]:
    output = _git(repo, "ls-files", "--stage", "-z")
    entries: list[IndexEntry] = []
    for record in output.split(b"\0"):
        if not record:
            continue
        metadata, separator, raw_path = record.partition(b"\t")
        if not separator:
            raise RuntimeError(f"malformed Git index entry in {repo}")
        fields = metadata.decode("ascii").split()
        if len(fields) != 3:
            raise RuntimeError(f"malformed Git index metadata in {repo}")
        mode, oid, stage_text = fields
        entries.append(IndexEntry(mode, oid, int(stage_text), os.fsdecode(raw_path)))
    return entries


def _object_format(repo: Path) -> str:
    value = _git(repo, "rev-parse", "--show-object-format").decode().strip()
    if value not in {"sha1", "sha256"}:
        raise RuntimeError(f"unsupported Git object format {value!r}")
    return value


def object_format(repo: Path) -> str:
    """Return a repository's Git object hash format."""
    return _object_format(repo)


def _fingerprint(path: Path, object_format: str) -> Fingerprint:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0)
    descriptor = os.open(path, flags)
    try:
        before = os.fstat(descriptor)
        if not stat.S_ISREG(before.st_mode):
            raise OSError(f"not a regular file: {path}")
        digest = hashlib.new(object_format)
        digest.update(f"blob {before.st_size}\0".encode("ascii"))
        while block := os.read(descriptor, 1024 * 1024):
            digest.update(block)
        after = os.fstat(descriptor)
    finally:
        os.close(descriptor)
    current = path.lstat()
    if (
        before.st_dev,
        before.st_ino,
        before.st_size,
        before.st_mode,
        before.st_mtime_ns,
        before.st_ctime_ns,
    ) != (
        after.st_dev,
        after.st_ino,
        after.st_size,
        after.st_mode,
        after.st_mtime_ns,
        after.st_ctime_ns,
    ) or (current.st_dev, current.st_ino) != (after.st_dev, after.st_ino):
        raise OSError(f"file changed while hashing: {path}")
    return Fingerprint(
        after.st_dev,
        after.st_ino,
        after.st_size,
        stat.S_IMODE(after.st_mode),
        after.st_mtime_ns,
        after.st_ctime_ns,
        after.st_atime_ns,
        digest.hexdigest(),
    )


def _stat_matches(path: Path, expected: Fingerprint) -> bool:
    try:
        current = path.lstat()
    except OSError:
        return False
    return (
        stat.S_ISREG(current.st_mode)
        and current.st_dev == expected.device
        and current.st_ino == expected.inode
        and current.st_size == expected.size
        and stat.S_IMODE(current.st_mode) == expected.mode
        and current.st_mtime_ns == expected.mtime_ns
        and current.st_ctime_ns == expected.ctime_ns
    )


def _tracked_head_changes(repo: Path) -> set[str]:
    return set(
        os.fsdecode(item)
        for item in _git(
            repo, "diff", "--cached", "--name-only", "-z", "--no-renames", "HEAD"
        ).split(b"\0")
        if item
    )


def _status(repo: Path) -> bytes:
    return _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")


def _is_regular_mode(mode: str) -> bool:
    return mode in {"100644", "100755"}


def _mode_matches(index_mode: str, file_mode: int) -> bool:
    return (index_mode == "100755") == bool(file_mode & 0o111)


def _safe_path(tree: Path, relative: str) -> Path | None:
    rel = Path(relative)
    if rel.is_absolute() or not rel.parts or ".." in rel.parts:
        return None
    current = tree
    for part in rel.parts[:-1]:
        current = current / part
        try:
            info = current.lstat()
        except OSError:
            return None
        if stat.S_ISLNK(info.st_mode) or not stat.S_ISDIR(info.st_mode):
            return None
    target = tree / rel
    try:
        info = target.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return target


def _recent_write(tree: Path, cutoff_ns: int) -> bool:
    def fail(error: OSError) -> None:
        raise error

    for raw_root, dirs, files in os.walk(tree, topdown=True, followlinks=False, onerror=fail):
        dirs[:] = [name for name in dirs if name != ".git"]
        for name in (*dirs, *files):
            item = Path(raw_root) / name
            if item.lstat().st_mtime_ns >= cutoff_ns:
                return True
    return False


def _active_guard_branches(scratch: Path) -> set[str]:
    branches: set[str] = set()
    if not scratch.is_dir():
        return branches
    for root in scratch.glob("run-guard-*"):
        if root.is_symlink() or not root.is_dir():
            continue
        for owner_path in root.rglob("owner.json"):
            if owner_path.is_symlink() or not owner_path.is_file():
                continue
            try:
                raw: object = json.loads(owner_path.read_text(encoding="utf-8"))
            except (OSError, ValueError) as exc:
                raise RuntimeError(f"cannot read active run guard: {owner_path}") from exc
            if isinstance(raw, dict):
                owner = cast(dict[str, Any], raw)
                code = owner.get("code")
                if isinstance(code, str) and (
                    (root / code / "DONE").exists() or (root / code / "RELEASED").exists()
                ):
                    continue
                branch = owner.get("branch")
                if isinstance(branch, str):
                    branches.add(branch)
    return branches


def _process_cwds() -> tuple[set[Path] | None, str | None]:
    try:
        result = subprocess.run(
            ["lsof", "-nP", "-d", "cwd", "-Fpn"],
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, f"lsof unavailable: {exc}"
    if result.returncode not in (0, 1) or result.stderr.strip():
        detail = result.stderr.strip() or f"lsof exited {result.returncode}"
        return None, detail
    paths: set[Path] = set()
    for line in result.stdout.splitlines():
        if line.startswith("n") and len(line) > 1:
            raw_path = Path(line[1:])
            if raw_path.is_absolute():
                paths.add(raw_path)
    return paths, None


def _process_in_tree(cwds: set[Path], tree: Path) -> bool:
    root = tree.resolve()
    return any(path == root or path.is_relative_to(root) for path in cwds)


def _prepare_trees(
    repo: Path,
    *,
    selected: str | None,
    protection: msa_delete.ProtectionSnapshot | None,
    process_cwds: set[Path] | None,
    process_error: str | None,
    main_repo: Path | None = None,
    guard_root: Path | None = None,
    now_ns: int | None = None,
) -> tuple[list[Worktree], Counter[str], list[tuple[str, str]]]:
    all_trees = _parse_worktrees(_git(repo, "worktree", "list", "--porcelain", "-z"))
    main = (main_repo or msa_delete.CANONICAL_REPO).resolve()
    selected_tree: Path | None = None
    if selected is not None:
        requested = Path(selected).expanduser()
        matches = [
            tree
            for tree in all_trees
            if (requested.is_absolute() and tree.path == requested)
            or (not requested.is_absolute() and tree.branch == selected)
        ]
        if len(matches) != 1:
            raise ValueError("--worktree must identify exactly one registered path or branch")
        selected_tree = matches[0].path
    cutoff_ns = (time.time_ns() if now_ns is None else now_ns) - 60 * 60 * 1_000_000_000
    active_branches = _active_guard_branches(
        guard_root or msa_delete.CANONICAL_REPO / ".task-data/_scratch"
    )
    prepared = msa_delete.prepare_protected_paths(protection) if protection is not None else []
    usable: list[Worktree] = []
    reasons: Counter[str] = Counter()
    samples: list[tuple[str, str]] = []

    def skip(path: Path, reason: str) -> None:
        reasons[reason] += 1
        if len(samples) < 100:
            samples.append((str(path), reason))

    for tree in all_trees:
        path = tree.path
        if path.resolve() == main:
            continue
        if selected_tree is not None and path != selected_tree:
            continue
        if tree.locked:
            skip(path, "Git worktree 已鎖定")
            continue
        if not path.is_dir() or path.is_symlink():
            skip(path, "工作樹不存在或是符號連結")
            continue
        if protection is None:
            skip(path, "無法取得保護路徑快照")
            continue
        if msa_delete.protected_overlap(path, protection, prepared) is not None:
            skip(path, "受保護工作樹")
            continue
        if tree.branch in active_branches:
            try:
                if _recent_write(path, cutoff_ns):
                    skip(path, "防重登記仍有效且 60 分鐘內有寫檔")
                    continue
            except OSError:
                skip(path, "無法確認近期寫檔狀態")
                continue
        if process_error is not None or process_cwds is None:
            skip(path, f"無法確認使用中的程序: {process_error or '狀態未知'}")
            continue
        if _process_in_tree(process_cwds, path):
            skip(path, "有程序工作目錄位於工作樹")
            continue
        usable.append(tree)
    return usable, reasons, samples


def prepare_trees(
    repo: Path,
    *,
    selected: str | None,
    protection: msa_delete.ProtectionSnapshot | None,
    process_cwds: set[Path] | None,
    process_error: str | None,
    main_repo: Path | None = None,
    guard_root: Path | None = None,
    now_ns: int | None = None,
) -> tuple[list[Worktree], Counter[str], list[tuple[str, str]]]:
    """Resolve registered worktrees against protections and process activity."""
    return _prepare_trees(
        repo,
        selected=selected,
        protection=protection,
        process_cwds=process_cwds,
        process_error=process_error,
        main_repo=main_repo,
        guard_root=guard_root,
        now_ns=now_ns,
    )


def _private(path: Path) -> int:
    return msa_delete.private_size_for_path(path)


def build_plan(
    repo: Path,
    *,
    min_size: int = DEFAULT_MIN_SIZE,
    selected: str | None = None,
    protection: msa_delete.ProtectionSnapshot | None = None,
    process_cwds: set[Path] | None = None,
    process_error: str | None = None,
    private_size: Callable[[Path], int] = _private,
    workers: int = 8,
    explicit_trees: Sequence[Path] | None = None,
) -> Plan:
    if protection is None and explicit_trees is None:
        raise ValueError("protection discovery is required")
    reason_counts = Counter[str]()
    skip_samples: list[tuple[str, str]] = []
    if explicit_trees is None:
        trees, reasons, samples = _prepare_trees(
            repo,
            selected=selected,
            protection=protection,
            process_cwds=process_cwds,
            process_error=process_error,
        )
        reason_counts.update(reasons)
        skip_samples.extend(samples)
        registered_count = len(
            _parse_worktrees(_git(repo, "worktree", "list", "--porcelain", "-z"))
        )
    else:
        trees = [Worktree(tree, None, False) for tree in explicit_trees]
        registered_count = len(trees)

    object_format = _object_format(repo)
    source_repo = repo
    if explicit_trees is None:
        try:
            repository_common = _git(
                repo, "rev-parse", "--path-format=absolute", "--git-common-dir"
            )
            canonical_common = _git(
                msa_delete.CANONICAL_REPO,
                "rev-parse",
                "--path-format=absolute",
                "--git-common-dir",
            )
            if repository_common.strip() == canonical_common.strip():
                source_repo = msa_delete.CANONICAL_REPO
        except RuntimeError:
            pass
    main_entries = _entries(source_repo)
    sources_by_oid: dict[str, list[tuple[Path, str]]] = defaultdict(list)
    for entry in main_entries:
        if entry.stage == 0 and _is_regular_mode(entry.mode):
            path = _safe_path(source_repo, entry.relative)
            if path is not None:
                sources_by_oid[entry.oid].append((path, entry.mode))

    raw_candidates: list[tuple[Worktree, IndexEntry, Path, os.stat_result, int]] = []
    group_counts: Counter[str] = Counter()
    statuses: dict[Path, bytes] = {}
    tree_inputs: list[tuple[Worktree, set[str], list[IndexEntry]]] = []
    for tree in trees:
        try:
            changed = _tracked_head_changes(tree.path)
            entries = _entries(tree.path)
        except (OSError, RuntimeError) as exc:
            reason_counts["Git 索引或狀態讀取失敗"] += 1
            if len(skip_samples) < 100:
                skip_samples.append((str(tree.path), str(exc)))
            continue
        tree_inputs.append((tree, changed, entries))
        for entry in entries:
            if entry.stage == 0 and _is_regular_mode(entry.mode):
                group_counts[entry.oid] += 1

    def skip_file(path: Path, reason: str) -> None:
        reason_counts[reason] += 1
        if len(skip_samples) < 1000:
            skip_samples.append((str(path), reason))

    for tree, changed, entries in tree_inputs:
        by_path: dict[str, list[IndexEntry]] = defaultdict(list)
        for entry in entries:
            by_path[entry.relative].append(entry)
        for path_entries in by_path.values():
            if any(entry.stage != 0 for entry in path_entries):
                skip_file(tree.path, "索引含衝突階段")
                continue
            entry = path_entries[0]
            if not _is_regular_mode(entry.mode):
                skip_file(tree.path / entry.relative, "符號連結、子模組或非一般檔")
                continue
            if entry.relative in changed:
                skip_file(tree.path / entry.relative, "Git 顯示有未提交改動")
                continue
            path = _safe_path(tree.path, entry.relative)
            if path is None:
                skip_file(tree.path / entry.relative, "缺檔、符號連結或非一般檔")
                continue
            try:
                info = path.lstat()
                if info.st_size < min_size:
                    skip_file(path, "小於最小檔案大小")
                    continue
                if info.st_nlink != 1:
                    skip_file(path, "硬連結")
                    continue
                if info.st_dev != tree.path.stat().st_dev:
                    skip_file(path, "不同磁碟")
                    continue
                if not _mode_matches(entry.mode, info.st_mode):
                    skip_file(path, "權限與 Git 索引不符")
                    continue
                private_bytes = private_size(path)
                if private_bytes < SHARED_PRIVATE_LIMIT:
                    skip_file(path, "已共用（獨占空間低於 64 KiB）")
                    continue
                if not os.access(path.parent, os.W_OK | os.X_OK) or not (
                    path.parent.stat().st_mode & 0o222
                ):
                    skip_file(path, "唯讀資料夾")
                    continue
                if group_counts[entry.oid] < 2 and not sources_by_oid.get(entry.oid):
                    skip_file(path, "沒有重複內容來源")
                    continue
                raw_candidates.append((tree, entry, path, info, private_bytes))
            except OSError as exc:
                skip_file(path, f"檔案屬性無法讀取: {exc}")

    # Compute each Git object hash in parallel; size and timestamps alone never
    # establish that the working file matches its index entry.
    from concurrent.futures import ThreadPoolExecutor

    verified: list[Candidate] = []

    def verify(
        item: tuple[Worktree, IndexEntry, Path, os.stat_result, int],
    ) -> tuple[Candidate | None, str | None]:
        tree, entry, path, info, private_bytes = item
        try:
            found = _fingerprint(path, object_format)
            if found.oid != entry.oid:
                return None, "實際 Git 雜湊不符索引"
            if (found.device, found.inode, found.size, found.mtime_ns) != (
                info.st_dev,
                info.st_ino,
                info.st_size,
                info.st_mtime_ns,
            ):
                return None, "雜湊期間檔案屬性改變"
            parent = path.parent.stat()
            return (
                Candidate(
                    tree.path,
                    path,
                    entry.relative,
                    entry.oid,
                    info.st_size,
                    private_bytes,
                    found,
                    parent.st_atime_ns,
                    parent.st_mtime_ns,
                ),
                None,
            )
        except OSError:
            return None, "無法安全重算 Git 雜湊"

    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for item, (candidate, reason) in zip(
            raw_candidates, pool.map(verify, raw_candidates), strict=True
        ):
            if candidate is None:
                reason_counts[reason or "內容核對失敗"] += 1
                if len(skip_samples) < 1000:
                    skip_samples.append((str(item[2]), reason or "內容核對失敗"))
            else:
                verified.append(candidate)

    grouped: dict[str, list[Candidate]] = defaultdict(list)
    for candidate in verified:
        grouped[candidate.oid].append(candidate)

    source_for_oid: dict[str, Path] = {}
    valid_candidates: list[Candidate] = []
    for oid, group in grouped.items():
        main_source: Path | None = None
        for path, mode in sources_by_oid.get(oid, []):
            try:
                info = path.lstat()
                if (
                    stat.S_ISREG(info.st_mode)
                    and info.st_nlink == 1
                    and _mode_matches(mode, info.st_mode)
                    and _fingerprint(path, object_format).oid == oid
                ):
                    main_source = path
                    break
            except OSError:
                continue
        if main_source is not None:
            source_for_oid[oid] = main_source
            valid_candidates.extend(group)
        elif len(group) > 1:
            first = min(group, key=lambda item: (str(item.tree), item.relative))
            source_for_oid[oid] = first.path
            if len(skip_samples) < 1000:
                skip_samples.append((str(first.path), "保留作為同內容來源"))
            reason_counts["保留作為同內容來源"] += 1
            valid_candidates.extend(item for item in group if item.path != first.path)
        else:
            reason_counts["找不到同內容來源"] += 1

    valid_candidates.sort(key=lambda item: (-item.private_bytes, -item.size, str(item.path)))
    estimated = sum(item.private_bytes for item in valid_candidates)
    return Plan(
        trees,
        registered_count,
        valid_candidates,
        source_for_oid,
        estimated,
        reason_counts,
        skip_samples,
        statuses,
    )


def _append_event(log: Path, event: dict[str, Any]) -> None:
    log.parent.mkdir(parents=True, exist_ok=True)
    normalized = json.loads(json.dumps(event, ensure_ascii=False))
    descriptor = os.open(
        log,
        os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0),
        0o600,
    )
    try:
        payload = (json.dumps(normalized, ensure_ascii=True, sort_keys=True) + "\n").encode()
        written = os.write(descriptor, payload)
        if written != len(payload):
            raise OSError("short recovery log write")
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _load_pending(log: Path) -> dict[str, dict[str, Any]]:
    if not log.exists():
        return {}
    pending: dict[str, dict[str, Any]] = {}
    with log.open("r", encoding="utf-8") as stream:
        for line in stream:
            if not line.strip():
                continue
            raw: object = json.loads(line)
            if not isinstance(raw, dict):
                continue
            event = cast(dict[str, Any], raw)
            identifier = event.get("id")
            if not isinstance(identifier, str):
                continue
            if event.get("event") == "intent":
                pending[identifier] = event
            elif event.get("event") in {"done", "recovered"}:
                pending.pop(identifier, None)
    return pending


def _restore_directory_times(path: Path, atime_ns: int, mtime_ns: int) -> None:
    os.utime(path, ns=(atime_ns, mtime_ns), follow_symlinks=False)


def _recover_pending(
    log: Path, allowed_trees: set[Path], object_format: str
) -> tuple[int, list[str]]:
    recovered = 0
    errors: list[str] = []
    for identifier, record in _load_pending(log).items():
        try:
            tree = Path(str(record["tree"]))
            target = Path(str(record["target"]))
            temp = Path(str(record["temp"]))
            if (
                tree not in allowed_trees
                or not target.is_relative_to(tree)
                or temp.parent != target.parent
            ):
                errors.append(f"{target}: 待恢復紀錄路徑不安全")
                continue
            if not temp.name.startswith(TEMP_PREFIX):
                errors.append(f"{target}: 暫存名稱不屬於本工具")
                continue
            old = record["old"]
            if not isinstance(old, dict):
                errors.append(f"{target}: 缺少原檔指紋")
                continue
            old_metadata = cast(dict[str, Any], old)
            old_inode = int(old_metadata["inode"])
            old_device = int(old_metadata["device"])
            expected_oid = str(record["oid"])
            parent_atime = int(record["directory_atime_ns"])
            parent_mtime = int(record["directory_mtime_ns"])
            if not os.path.lexists(temp):
                current = _fingerprint(target, object_format)
                if (
                    current.oid == expected_oid
                    and current.mode == int(old_metadata["mode"])
                    and current.mtime_ns == int(old_metadata["mtime_ns"])
                ):
                    _restore_directory_times(target.parent, parent_atime, parent_mtime)
                    _append_event(
                        log,
                        {"event": "recovered", "id": identifier, "target": str(target)},
                    )
                    recovered += 1
                    continue
                errors.append(f"{target}: 暫存檔遺失且目標狀態不符")
                continue
            temp_info = temp.lstat()
            target_info = target.lstat()
            if (target_info.st_dev, target_info.st_ino) == (old_device, old_inode):
                # The exchange never happened. The destination still has its
                # original inode, so a verified clone at the temporary name
                # is disposable even if a writer changed the destination.
                clone_now = _fingerprint(temp, object_format)
                if clone_now.oid != expected_oid:
                    errors.append(f"{target}: before-exchange 暫存檔內容不符，保留現況")
                    continue
                temp.unlink()
                _restore_directory_times(target.parent, parent_atime, parent_mtime)
                _append_event(
                    log,
                    {"event": "recovered", "id": identifier, "target": str(target)},
                )
                recovered += 1
                continue
            if (temp_info.st_dev, temp_info.st_ino) == (old_device, old_inode):
                old_path, clone_path = temp, target
            else:
                errors.append(f"{target}: 交換狀態不明，保留兩個完整檔案")
                continue
            old_now = _fingerprint(old_path, object_format)
            clone_now = _fingerprint(clone_path, object_format)
            if (
                old_now.oid != expected_oid
                or clone_now.oid != expected_oid
                or old_now.mode != int(old_metadata["mode"])
                or old_now.mtime_ns != int(old_metadata["mtime_ns"])
            ):
                errors.append(f"{target}: 暫存或目標內容已變，保留現況")
                continue
            temp.unlink()
            _restore_directory_times(target.parent, parent_atime, parent_mtime)
            _append_event(
                log,
                {"event": "recovered", "id": identifier, "target": str(target)},
            )
            recovered += 1
        except (KeyError, OSError, TypeError, ValueError) as exc:
            errors.append(f"{record.get('target', '?')}: {type(exc).__name__}: {exc}")
    return recovered, errors


def recover_pending(
    log: Path, allowed_trees: set[Path], object_format: str
) -> tuple[int, list[str]]:
    """Recover complete clone/exchange operations left by an interrupted run."""
    return _recover_pending(log, allowed_trees, object_format)


def _rename_swap(left: Path, right: Path) -> None:
    function = getattr(ctypes.CDLL(None, use_errno=True), "renamex_np", None)
    if function is None:
        raise OSError("atomic rename exchange is unavailable")
    function.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    function.restype = ctypes.c_int
    if function(os.fsencode(left), os.fsencode(right), RENAME_SWAP) != 0:
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error), str(left), str(right))


def _replace_one(
    candidate: Candidate,
    source: Path,
    log: Path,
    object_format: str,
    *,
    clone_file: Callable[[Path, Path], None] | None = None,
    exchange: Callable[[Path, Path], None] | None = None,
    phase_hook: Callable[[str, Path], None] | None = None,
) -> tuple[bool, str]:
    clone = clone_file or msa_worktree_new._clonefile  # pyright: ignore[reportPrivateUsage]
    swap = exchange or _rename_swap
    identifier = secrets.token_hex(12)
    temporary = candidate.path.parent / f"{TEMP_PREFIX}{identifier}.tmp"
    parent_atime = candidate.directory_atime_ns
    parent_mtime = candidate.directory_mtime_ns
    intent = {
        "event": "intent",
        "id": identifier,
        "tree": str(candidate.tree),
        "target": str(candidate.path),
        "temp": str(temporary),
        "oid": candidate.oid,
        "old": {
            "device": candidate.before.device,
            "inode": candidate.before.inode,
            "size": candidate.before.size,
            "mode": candidate.before.mode,
            "mtime_ns": candidate.before.mtime_ns,
            "atime_ns": candidate.before.atime_ns,
        },
        "directory_atime_ns": parent_atime,
        "directory_mtime_ns": parent_mtime,
    }
    _append_event(log, intent)
    exchanged = False
    try:
        source_before = _fingerprint(source, object_format)
        target_before = _fingerprint(candidate.path, object_format)
        if source_before.oid != candidate.oid:
            raise OSError("source Git object changed")
        if not candidate.before.unchanged(target_before):
            raise OSError("target changed after preview")
        if source_before.device != target_before.device:
            raise OSError("source and target are on different filesystems")
        clone(source, temporary)
        cloned = _fingerprint(temporary, object_format)
        if cloned.oid != candidate.oid:
            raise OSError("clone content does not match the Git object")
        shutil.copystat(candidate.path, temporary, follow_symlinks=False)
        os.chmod(temporary, candidate.before.mode, follow_symlinks=False)
        os.utime(
            temporary,
            ns=(candidate.before.atime_ns, candidate.before.mtime_ns),
            follow_symlinks=False,
        )
        if phase_hook is not None:
            phase_hook("before_exchange", candidate.path)
        if not _stat_matches(candidate.path, candidate.before):
            raise OSError("target changed immediately before exchange")
        _rename_swap(temporary, candidate.path) if exchange is None else swap(
            temporary, candidate.path
        )
        exchanged = True
        if phase_hook is not None:
            phase_hook("after_exchange", candidate.path)
        installed = _fingerprint(candidate.path, object_format)
        removed = _fingerprint(temporary, object_format)
        if installed.oid != candidate.oid or (removed.device, removed.inode) != (
            candidate.before.device,
            candidate.before.inode,
        ):
            raise OSError("atomic exchange returned unexpected file identities")
        if (
            removed.device,
            removed.inode,
            removed.size,
            removed.mode,
            removed.mtime_ns,
            removed.oid,
        ) != (
            candidate.before.device,
            candidate.before.inode,
            candidate.before.size,
            candidate.before.mode,
            candidate.before.mtime_ns,
            candidate.before.oid,
        ):
            # Restore the current original before cleaning up our verified clone.
            swap(temporary, candidate.path)
            exchanged = False
            raise OSError("original file changed during exchange; restored it")
        if phase_hook is not None:
            phase_hook("before_cleanup", candidate.path)
        temporary.unlink()
        _restore_directory_times(candidate.path.parent, parent_atime, parent_mtime)
        _append_event(log, {"event": "done", "id": identifier, "target": str(candidate.path)})
        return True, "replaced"
    except Exception as exc:
        if not exchanged and temporary.exists():
            try:
                target_now = _fingerprint(candidate.path, object_format)
                if (target_now.device, target_now.inode) == (
                    candidate.before.device,
                    candidate.before.inode,
                ) and stat.S_ISREG(temporary.lstat().st_mode):
                    temporary.unlink()
                    _restore_directory_times(candidate.path.parent, parent_atime, parent_mtime)
                    _append_event(
                        log, {"event": "done", "id": identifier, "target": str(candidate.path)}
                    )
            except OSError:
                pass
        return False, f"{type(exc).__name__}: {exc}"


def replace_one(
    candidate: Candidate,
    source: Path,
    log: Path,
    object_format: str,
    *,
    clone_file: Callable[[Path, Path], None] | None = None,
    exchange: Callable[[Path, Path], None] | None = None,
    phase_hook: Callable[[str, Path], None] | None = None,
) -> tuple[bool, str]:
    """Recheck and atomically replace one candidate file."""
    return _replace_one(
        candidate,
        source,
        log,
        object_format,
        clone_file=clone_file,
        exchange=exchange,
        phase_hook=phase_hook,
    )


def _df_available() -> int:
    result = subprocess.run(
        ["df", "-k", "/System/Volumes/Data"], capture_output=True, text=True, check=False
    )
    if result.returncode != 0:
        return -1
    rows = result.stdout.splitlines()
    if len(rows) < 2:
        return -1
    fields = rows[-1].split()
    try:
        return int(fields[3]) * 1024
    except (IndexError, ValueError):
        return -1


def df_available() -> int:
    """Return available bytes reported by df for the data volume."""
    return _df_available()


def execute_plan(
    plan: Plan,
    *,
    log: Path = DEFAULT_LOG,
    object_format: str = "sha1",
    private_size: Callable[[Path], int] = _private,
    phase_hook: Callable[[str, Path], None] | None = None,
) -> Outcome:
    candidate_trees = {candidate.tree for candidate in plan.candidates}
    unavailable_trees: set[Path] = set()
    for tree in candidate_trees:
        try:
            plan.statuses[tree] = _status(tree)
        except RuntimeError:
            unavailable_trees.add(tree)
            plan.skip_reasons["執行前無法讀取唯讀 git status"] += sum(
                candidate.tree == tree for candidate in plan.candidates
            )
    if unavailable_trees:
        plan.candidates = [
            candidate for candidate in plan.candidates if candidate.tree not in unavailable_trees
        ]
    started_at = time.perf_counter()
    before_free = _df_available()
    replaced = 0
    saved_bytes = 0
    skipped = sum(plan.skip_reasons.values())
    reasons: Counter[str] = Counter(plan.skip_reasons)
    processed_trees: set[Path] = set()
    for index, candidate in enumerate(plan.candidates, start=1):
        processed_trees.add(candidate.tree)
        source = plan.sources[candidate.oid]
        try:
            current_private = private_size(candidate.path)
            if current_private < SHARED_PRIVATE_LIMIT:
                skipped += 1
                reasons["檔案已經共用"] += 1
                _append_event(
                    log, {"event": "skip", "path": str(candidate.path), "reason": "already-shared"}
                )
                continue
        except OSError as exc:
            skipped += 1
            reasons["無法確認獨占空間"] += 1
            _append_event(log, {"event": "skip", "path": str(candidate.path), "reason": str(exc)})
            continue
        ok, detail = _replace_one(
            candidate,
            source,
            log,
            object_format,
            phase_hook=phase_hook,
        )
        if ok:
            replaced += 1
            saved_bytes += candidate.private_bytes
        else:
            skipped += 1
            reasons[detail.split(":", 1)[0]] += 1
            _append_event(log, {"event": "skip", "path": str(candidate.path), "reason": detail})
        if index % 200 == 0:
            elapsed = max(time.perf_counter() - started_at, 0.001)
            remaining = elapsed / index * (len(plan.candidates) - index)
            print(
                f"進度 {index}/{len(plan.candidates)}；已替換 {replaced}；"
                f"估計釋出 {saved_bytes / GIB:.3f} GiB；"
                f"預估剩餘 {remaining / 60:.1f} 分"
            )
    changed: list[Path] = []
    for tree in sorted(processed_trees):
        try:
            if _status(tree) != plan.statuses.get(tree, b""):
                changed.append(tree)
        except RuntimeError:
            changed.append(tree)
    after_free = _df_available()
    return Outcome(
        replaced,
        skipped,
        plan.estimated_bytes,
        before_free,
        after_free,
        tuple(changed),
        dict(reasons),
    )


def _discover_protection(repo: Path) -> msa_delete.ProtectionSnapshot:
    runtime = dataclasses.replace(
        msa_delete.default_runtime(),
        repo=msa_delete.CANONICAL_REPO,
        protected_file=msa_delete.CANONICAL_REPO / "tools/protected_paths.txt",
        main_checkout=msa_delete.CANONICAL_REPO,
    )
    manager = msa_delete.DeleteManager(runtime)
    snapshot = manager._collect_shared_protections()  # pyright: ignore[reportPrivateUsage]
    if snapshot.errors or snapshot.gh_error:
        raise RuntimeError(
            "保護路徑來源無法完整檢查：" + "; ".join([*snapshot.errors, snapshot.gh_error or ""])
        )
    return snapshot


def _print_plan(plan: Plan) -> None:
    print(f"登記工作樹: {plan.registered_trees}")
    print(f"可檢查工作樹: {len(plan.trees)}")
    print(f"候選檔案: {len(plan.candidates)}")
    print(f"預估可省獨占空間: {plan.estimated_bytes / GIB:.3f} GiB")
    print(f"略過項目: {sum(plan.skip_reasons.values())}")
    for reason, count in sorted(plan.skip_reasons.items()):
        print(f"略過 {count}: {reason}")
    for path, reason in plan.skip_samples:
        print(f"略過樣本: {path}; {reason}")


def _main(argv: Sequence[str] | None = None) -> int:
    version_status = msa_main_freshness.check_official_tool_version(
        "msa_worktree_share_blocks", argv, tool_path=Path(__file__)
    )
    if version_status:
        return version_status
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--execute", action="store_true", help="確認後以 APFS clonefile 共用檔案區塊"
    )
    parser.add_argument(
        "--min-size", type=int, default=DEFAULT_MIN_SIZE, help="最小檔案大小（bytes）"
    )
    parser.add_argument("--worktree", help="一個已登記工作樹的絕對路徑或 branch 名稱")
    parser.add_argument("--log", type=Path, default=DEFAULT_LOG, help="執行紀錄與中斷恢復日誌")
    args = parser.parse_args(argv)
    if args.min_size < 1:
        parser.error("--min-size 必須大於 0")
    repo = Path(__file__).resolve().parents[1]
    try:
        protection = _discover_protection(repo)
        cwd_paths, process_error = _process_cwds()
        plan = build_plan(
            repo,
            min_size=args.min_size,
            selected=args.worktree,
            protection=protection,
            process_cwds=cwd_paths,
            process_error=process_error,
        )
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    _print_plan(plan)
    if not args.execute:
        return 0
    if not sys.stdin.isatty():
        print("ERROR: --execute 需要互動終端機輸入 y。", file=sys.stderr)
        return 2
    print("確認以 APFS clonefile 共享以上檔案空間？輸入 y 執行：", end="", flush=True)
    if sys.stdin.readline().strip() != "y":
        print("已取消。")
        return 1
    try:
        object_format = _object_format(repo)
        protection = _discover_protection(repo)
        cwd_paths, process_error = _process_cwds()
        fresh_plan = build_plan(
            repo,
            min_size=args.min_size,
            selected=args.worktree,
            protection=protection,
            process_cwds=cwd_paths,
            process_error=process_error,
        )
        approved = {
            (candidate.tree, candidate.relative, candidate.oid) for candidate in plan.candidates
        }
        allowed = {tree.path for tree in fresh_plan.trees}
        recovered, recovery_errors = _recover_pending(args.log, allowed, object_format)
        if recovery_errors:
            for error in recovery_errors:
                print(f"恢復略過: {error}")
            return 2
        if recovered:
            print(f"已安全恢復上次中斷的暫存檔: {recovered}")
        # Rebuild after recovery so final status comparison starts from a clean baseline.
        plan = build_plan(
            repo,
            min_size=args.min_size,
            selected=args.worktree,
            protection=protection,
            process_cwds=cwd_paths,
            process_error=process_error,
        )
        plan.candidates = [
            candidate
            for candidate in plan.candidates
            if (candidate.tree, candidate.relative, candidate.oid) in approved
        ]
        outcome = execute_plan(plan, log=args.log, object_format=object_format)
    except (OSError, RuntimeError, ValueError) as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    print(f"df 可用空間前後: {outcome.df_before / GIB:.3f} → {outcome.df_after / GIB:.3f} GiB")
    print(f"原子交換完成: {outcome.replaced}; 略過: {outcome.skipped}")
    for reason, count in sorted(outcome.reasons.items()):
        print(f"略過 {count}: {reason}")
    if outcome.changed_status:
        for tree in outcome.changed_status:
            print(f"ERROR: git status 與處理前不同: {tree}")
        return 1
    print("每個處理工作樹的唯讀 git status 與處理前相同。")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
