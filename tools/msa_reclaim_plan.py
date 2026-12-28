"""Build a read-only, consolidated reclaim plan for local project artifacts."""

# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import time
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, as_completed, wait
from contextlib import suppress
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TypeVar, cast

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import msa_delete, msa_merge, msa_worktree_salvage
from tools.msa_space_snapshot import private_size_for_path

WORKTREE_CATEGORIES = (
    "DELETE_NOW",
    "SALVAGE_NOW",
    "RECENT",
    "DIRTY_NOT_SALVAGEABLE",
    "OPEN_PR",
    "UNPUSHED",
    "IGNORED_ARTIFACTS",
    "LOCKED",
    "PROTECTED",
    "ERROR",
)
OTHER_CATEGORIES = (
    "STALE_PREVIEW_DELETE_NOW",
    "BACKUP_DELETE_NOW",
    "CLONE_DELETE_NOW",
    "CLONE_UNKNOWN",
)
SCRATCH_CATEGORIES = (
    "SCRATCH_INFRA",
    "SCRATCH_CLONE",
    "SCRATCH_HAS_DATABASE",
    "SCRATCH_ACTIVE",
    "SCRATCH_REFERENCED",
    "SCRATCH_OPEN",
    "SCRATCH_DELETE_NOW",
    "SCRATCH_UNKNOWN",
)
ALL_CATEGORIES = (*WORKTREE_CATEGORIES, *OTHER_CATEGORIES, *SCRATCH_CATEGORIES)
ORIGIN_MAIN_REF = "refs/heads/main"
SCRATCH_INFRA_NAMES = {
    "space-leases": "tools/msa_space_lease.py stores lease state here",
    "space-snapshots": "tools/msa_space_snapshot.py stores snapshots here",
    "msa_backup_retention_log": "tools/msa_backup_retention.py stores its log here",
    "msa_delete_log": "tools/msa_delete.py stores its log here",
    "msa_compress_log": "tools/msa_compress.py stores its log here",
    "merge_pending_audit": "tools/msa_delete.py stores merge audit state here",
    "worktree-salvage": "reserved by worktree salvage workflows",
    "post-merge-reclaim": "reserved post-merge reclaim state",
    "msa-guard-attempts": "reserved run-guard attempt state",
}
DATABASE_SUFFIXES = (".sqlite3", ".sqlite", ".db", "-wal", "-journal")
SCRATCH_INSPECTION_WORKERS = 8
SALVAGE_PREVIEW_WORKERS = 8
SALVAGE_PREVIEW_TIMEOUT_SECONDS = 120
WORKTREE_DELETE_WORKERS = 16
WORKTREE_DELETE_TIMEOUT_SECONDS = 120
WORKTREE_STATE_TIMEOUT_SECONDS = 45
WORKTREE_FINGERPRINT_WORKERS = 32

# A list is usable only when every source named here returned a complete result.
# Keep these dependencies centralized; count nulling and Owner instructions share them.
LIST_SOURCE_DEPENDENCIES: dict[str, tuple[str, ...]] = {
    "stale_previews": ("stale_previews",),
    "backups": ("retention",),
    "clones": ("holders",),
    "worktrees": ("worktrees", "protection_snapshot", "worktree_context"),
    "scratch": ("scratch", "holders"),
    "salvage": ("worktrees", "protection_snapshot", "worktree_context", "salvage"),
}
LIST_CATEGORIES: dict[str, tuple[str, ...]] = {
    "stale_previews": ("STALE_PREVIEW_DELETE_NOW",),
    "backups": ("BACKUP_DELETE_NOW",),
    "clones": ("CLONE_DELETE_NOW",),
    "worktrees": ("DELETE_NOW",),
    "scratch": ("SCRATCH_DELETE_NOW",),
    "salvage": ("SALVAGE_NOW",),
}

Runner = Callable[..., subprocess.CompletedProcess[str]]
DecisionFor = Callable[[Path], msa_delete.Decision]
PrivateSizeFor = Callable[[Path], int | None]
JsonObject = dict[str, object]
_Result = TypeVar("_Result")


@dataclass(frozen=True)
class _WorktreeContext:
    records: tuple[tuple[Path, str | None], ...]
    trees: tuple[Path, ...]
    locked: dict[Path, str]
    protections: msa_delete.ProtectionSnapshot
    protected_paths: list[tuple[msa_delete.ProtectedPath, set[Path]]]
    busy_branches: set[str]
    roots: tuple[Path, ...]
    aliases: dict[Path, set[Path]]
    states_by_path: dict[str, msa_delete.Worktree]
    states_by_target: dict[str, tuple[msa_delete.Worktree, ...]]
    worktree_list: subprocess.CompletedProcess[str]
    worktree_entries: list[dict[str, str]]
    path_index: tuple[dict[Path, int], dict[Path, int]]
    recent_conversation_paths: set[str]
    recent_conversation_targets: set[str]
    recent_conversation_error: str | None


class _PreparedWorktreeDeleteManager(msa_delete.DeleteManager):
    """Reuse one immutable worktree and protection snapshot for each target."""

    def __init__(self, runtime: msa_delete.Runtime, context: _WorktreeContext) -> None:
        super().__init__(runtime)
        self.context = context
        self._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]
        self._batch_protections = context.protections  # pyright: ignore[reportPrivateUsage]
        self._batch_snapshot_at = time.monotonic()  # pyright: ignore[reportPrivateUsage]
        self._batch_worktree_list = context.worktree_list  # pyright: ignore[reportPrivateUsage]
        self._batch_worktree_entries = context.worktree_entries  # pyright: ignore[reportPrivateUsage]
        self._batch_path_index = context.path_index  # pyright: ignore[reportPrivateUsage]
        self.recent_conversation_paths = context.recent_conversation_paths
        self._recent_conversation_targets = context.recent_conversation_targets
        self.recent_conversation_error = context.recent_conversation_error

    def _collect_target_protections(  # pyright: ignore[reportPrivateUsage]
        self, snapshot: msa_delete.ProtectionSnapshot, target: Path
    ) -> None:
        snapshot.worktrees = list(
            self.context.states_by_target.get(os.path.normpath(str(target)), ())
        )
        snapshot.open_pr_branches = self.context.protections.open_pr_branches
        snapshot.gh_error = self.context.protections.gh_error

    def _worktree_states(  # pyright: ignore[reportPrivateUsage]
        self, target: Path
    ) -> list[msa_delete.Worktree]:
        return list(self.context.states_by_target.get(os.path.normpath(str(target)), ()))


def _run(argv: Sequence[str], *, cwd: Path, timeout: int = 180) -> subprocess.CompletedProcess[str]:
    try:
        return subprocess.run(
            list(argv),
            cwd=cwd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=timeout,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return subprocess.CompletedProcess(list(argv), 127, "", str(exc))


def _require_success(
    runner: Runner, argv: Sequence[str], *, cwd: Path, source: str, timeout: int = 180
) -> subprocess.CompletedProcess[str]:
    result = runner(argv, cwd=cwd, timeout=timeout)
    if result.returncode != 0:
        detail = result.stderr.strip() or result.stdout.strip() or "no details"
        raise RuntimeError(f"{source} exited {result.returncode}: {detail}")
    return result


def _is_gh_timeout(error: str | None) -> bool:
    if not error:
        return False
    lowered = error.casefold()
    return any(token in lowered for token in ("timed out", "timeout", "逾時"))


def _parse_json(text: str, source: str) -> object:
    try:
        value: object = json.loads(text)
        return json.loads(json.dumps(value, ensure_ascii=False))
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise RuntimeError(f"{source} returned invalid JSON: {exc}") from exc


def _object(value: object, source: str) -> JsonObject:
    if not isinstance(value, dict):
        raise RuntimeError(f"{source} JSON is not an object")
    return cast(JsonObject, value)


def _object_list(value: object) -> list[JsonObject]:
    if not isinstance(value, list):
        return []
    values = cast(list[object], value)
    return [cast(JsonObject, item) for item in values if isinstance(item, dict)]


def adaptive_worker_count(
    worker_count: int, *, load_1m: float | None = None, cpu_count: int | None = None
) -> int:
    """Reduce fan-out when the host's one-minute load is high for its CPU count."""
    if worker_count < 1:
        raise ValueError("worker count must be positive")
    if cpu_count is None:
        cpu_count = os.cpu_count() or 1
    cpu_count = max(1, cpu_count)
    if load_1m is None:
        try:
            load_1m = os.getloadavg()[0]
        except (AttributeError, OSError):
            return worker_count
    pressure = max(0.0, load_1m) / cpu_count
    if pressure >= 2.0:
        return max(1, worker_count // 4)
    if pressure >= 1.0:
        return max(1, worker_count // 2)
    if pressure >= 0.75:
        return max(1, (worker_count * 3) // 4)
    return worker_count


def _source_failure_reason(
    source: str,
    source_statuses: JsonObject,
    source_failures: Sequence[Mapping[str, object]],
) -> str | None:
    raw_status = source_statuses.get(source)
    status: JsonObject = cast(JsonObject, raw_status) if isinstance(raw_status, dict) else {}
    if status.get("status") in {"ok", "partial"}:
        return None
    detail = status.get("reason")
    if not isinstance(detail, str) or not detail:
        failure = next(
            (item for item in source_failures if item.get("source") == source), None
        )
        detail = failure.get("error") if failure is not None else None
    label = str(status.get("status", "missing"))
    return f"{source}={label}" + (f": {detail}" if isinstance(detail, str) and detail else "")


def list_unavailable_reason(
    list_name: str,
    source_statuses: JsonObject,
    source_failures: Sequence[Mapping[str, object]],
) -> str | None:
    """Return why a list is disabled, using the shared dependency declaration."""
    dependencies = LIST_SOURCE_DEPENDENCIES.get(list_name)
    if dependencies is None:
        raise ValueError(f"unknown owner list: {list_name}")
    reasons = [
        reason
        for source in dependencies
        if (reason := _source_failure_reason(source, source_statuses, source_failures))
        is not None
    ]
    return "；".join(reasons) if reasons else None


def _stale_preview_items(
    root: Path, private_size: PrivateSizeFor
) -> list[JsonObject]:
    directory = root / "data" / "databases"
    items: list[JsonObject] = []
    for preview in msa_merge._inspect_previews(directory):  # pyright: ignore[reportPrivateUsage]
        if not preview.stale:
            continue
        items.append(
            {
                "path": str(preview.path),
                "category": "STALE_PREVIEW_DELETE_NOW",
                "reason": preview.reason,
                "logical_bytes": preview.size,
                "private_bytes": private_size(preview.path),
                "data_source": "tools/msa_merge.py --clean-stale-previews",
            }
        )
    return items


def _worktree_snapshot(
    runner: Runner, root: Path
) -> tuple[list[tuple[Path, str | None]], dict[str, dict[str, str]]]:
    result = _require_success(
        runner,
        ["git", "-C", str(root), "worktree", "list", "--porcelain", "-z"],
        cwd=root,
        source="git worktree list",
        timeout=60,
    )
    raw = os.fsencode(result.stdout)
    records = msa_worktree_salvage.parse_worktree_records(raw)
    details: dict[str, dict[str, str]] = {}
    current: dict[str, str] = {}
    for token in raw.split(b"\0"):
        if not token:
            if "worktree" in current:
                details[os.path.normpath(current["worktree"])] = dict(current)
            current = {}
            continue
        key, separator, value = token.partition(b" ")
        if separator:
            current[os.fsdecode(key)] = os.fsdecode(value)
        elif key == b"locked":
            current["locked"] = ""
    if "worktree" in current:
        details[os.path.normpath(current["worktree"])] = dict(current)
    return records, details


def _read_worktree_state(
    runtime: msa_delete.Runtime, path: Path, head: str, branch: str | None
) -> msa_delete.Worktree:
    """Read status and upstream state with one bounded status call per worktree."""
    args = [
        "git",
        "-c",
        "core.fsmonitor=false",
        "--no-optional-locks",
        "-C",
        str(path),
        "status",
        "--porcelain",
        "--branch",
        "--untracked-files=all",
        "--ignored=matching",
    ]
    if not path.exists():
        return msa_delete.Worktree(path, head, branch, True, True, "worktree 路徑不存在")
    try:
        status = subprocess.run(
            args,
            cwd=path,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=WORKTREE_STATE_TIMEOUT_SECONDS,
        )
    except subprocess.TimeoutExpired:
        return msa_delete.Worktree(
            path,
            head,
            branch,
            True,
            True,
            f"git status timed out after {WORKTREE_STATE_TIMEOUT_SECONDS} seconds",
        )
    except OSError as exc:
        return msa_delete.Worktree(path, head, branch, True, True, str(exc))
    if status.returncode != 0:
        detail = status.stderr.strip() or status.stdout.strip() or "no details"
        return msa_delete.Worktree(path, head, branch, True, True, detail)

    status_lines = tuple(line for line in status.stdout.splitlines() if not line.startswith("## "))
    dirty = any(not line.startswith("!! ") for line in status_lines)
    ignored_artifacts = tuple(
        line
        for line in status_lines
        if line.startswith("!! ") and not msa_delete._is_ignored_regenerable_cache_entry(  # pyright: ignore[reportPrivateUsage]
            line, path
        )
    )
    header = next((line[3:] for line in status.stdout.splitlines() if line.startswith("## ")), "")
    upstream: str | None = None
    tracking_gone = " [gone]" in header
    if "..." in header:
        upstream_part = header.partition("...")[2]
        upstream = upstream_part.split(" [", maxsplit=1)[0].strip()
    if upstream and not tracking_gone:
        tracking = header.partition(" [")[2].rstrip("]")
        ahead_match = re.search(r"(?:^|, )ahead (\d+)(?:,|$)", tracking)
        if tracking and "ahead" in tracking and ahead_match is None:
            return msa_delete.Worktree(
                path,
                head,
                branch,
                dirty,
                True,
                "無法解析 upstream ahead commit 數量",
                ignored_artifacts,
            )
        unpushed = bool(ahead_match and int(ahead_match.group(1)) > 0)
        push_error = None
    else:
        try:
            remote = subprocess.run(
                [
                    "git",
                    "-c",
                    "core.fsmonitor=false",
                    "--no-optional-locks",
                    "-C",
                    str(path),
                    "branch",
                    "--remotes",
                    "--contains",
                    "HEAD",
                ],
                cwd=path,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                check=False,
                timeout=WORKTREE_STATE_TIMEOUT_SECONDS,
            )
        except subprocess.TimeoutExpired:
            return msa_delete.Worktree(
                path,
                head,
                branch,
                dirty,
                True,
                f"git branch --remotes timed out after {WORKTREE_STATE_TIMEOUT_SECONDS} seconds",
                ignored_artifacts,
            )
        except OSError as exc:
            return msa_delete.Worktree(path, head, branch, dirty, True, str(exc), ignored_artifacts)
        if remote.returncode != 0:
            detail = remote.stderr.strip() or remote.stdout.strip() or "no details"
            return msa_delete.Worktree(path, head, branch, dirty, True, detail, ignored_artifacts)
        unpushed = not bool(remote.stdout.strip())
        push_error = None
    return msa_delete.Worktree(
        path, head, branch, dirty, unpushed, push_error, ignored_artifacts
    )


def _build_worktree_context(
    runtime: msa_delete.Runtime,
    records: Sequence[tuple[Path, str | None]],
    protected: msa_delete.ProtectionSnapshot,
    *,
    worker_count: int = WORKTREE_DELETE_WORKERS,
    recent: msa_delete.DeleteManager | None = None,
) -> _WorktreeContext:
    """Load expensive shared state once and bound independent worktree status reads."""
    if worker_count < 1:
        raise ValueError("worktree state worker count must be positive")
    root = runtime.main_checkout or runtime.repo
    record_tuple = tuple(records)
    trees = tuple(path for path, _lock_reason in records)
    locked = {path: reason for path, reason in records if reason is not None}
    roots = msa_worktree_salvage.candidate_roots(runtime)
    secondary = [path for path in trees if not _same_path(path, root)]
    aliases = {path: msa_delete._path_aliases(path) for path in secondary}  # pyright: ignore[reportPrivateUsage]

    seed = msa_delete.DeleteManager(runtime)
    seed._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]
    worktree_entries = seed._worktree_entries()  # pyright: ignore[reportPrivateUsage]
    worktree_list = seed._batch_worktree_list  # pyright: ignore[reportPrivateUsage]
    if worktree_list is None:
        raise RuntimeError("worktree list cache was not populated")
    path_index = seed._batch_path_index  # pyright: ignore[reportPrivateUsage]
    if path_index is None:
        seed._protected_overlap(root, protected)  # pyright: ignore[reportPrivateUsage]
        path_index = seed._batch_path_index  # pyright: ignore[reportPrivateUsage]
    if path_index is None:
        raise RuntimeError("protected path index was not populated")

    shared = msa_delete.ProtectionSnapshot(
        paths=protected.paths,
        labels=protected.labels,
        errors=list(protected.errors),
    )
    first_target = next(
        (path for path in secondary if path not in locked),
        secondary[0] if secondary else None,
    )
    if first_target is not None and not shared.errors:
        seed._collect_target_protections(shared, first_target)  # pyright: ignore[reportPrivateUsage]
    if not shared.worktrees:
        shared.worktrees = []

    entries_by_path = {
        os.path.normpath(value["worktree"]): value
        for value in worktree_entries
        if isinstance(value.get("worktree"), str)
    }
    paths_to_read = [path for path in secondary if path not in locked]

    def read(path: Path) -> msa_delete.Worktree:
        entry = entries_by_path.get(os.path.normpath(str(path)), {})
        raw_branch = entry.get("branch")
        branch = raw_branch.removeprefix("refs/heads/") if raw_branch else None
        return _read_worktree_state(runtime, path, entry.get("HEAD", ""), branch)

    states: dict[str, msa_delete.Worktree] = {}
    if paths_to_read:
        with ThreadPoolExecutor(
            max_workers=min(worker_count, len(paths_to_read)),
            thread_name_prefix="msa-worktree-state",
        ) as pool:
            futures = {pool.submit(read, path): path for path in paths_to_read}
            for completed, future in enumerate(as_completed(futures), start=1):
                path = futures[future]
                try:
                    state = future.result()
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                    state = msa_delete.Worktree(
                        path, "", None, True, True, f"worktree state check failed: {exc}"
                    )
                states[os.path.normpath(str(path))] = state
                if completed == 1 or completed % 25 == 0 or completed == len(paths_to_read):
                    print(
                        f"msa_reclaim_plan: worktree states {completed}/{len(paths_to_read)}",
                        file=sys.stderr,
                        flush=True,
                    )

    aliases_for_records = dict(aliases)
    for tree in trees:
        if tree not in aliases_for_records:
            aliases_for_records[tree] = msa_delete._path_aliases(tree)  # pyright: ignore[reportPrivateUsage]
    states_by_target: dict[str, tuple[msa_delete.Worktree, ...]] = {}
    for target in trees:
        target_aliases = aliases_for_records[target]
        matched: list[msa_delete.Worktree] = []
        for candidate in secondary:
            candidate_aliases = aliases_for_records[candidate]
            if any(
                msa_delete._paths_overlap(left, right)  # pyright: ignore[reportPrivateUsage]
                for left in target_aliases
                for right in candidate_aliases
            ):
                state = states.get(os.path.normpath(str(candidate)))
                if state is not None:
                    matched.append(state)
        states_by_target[os.path.normpath(str(target))] = tuple(matched)

    recent_targets = {
        str(Path(os.path.normpath(str(path))).expanduser().absolute()) for path in paths_to_read
    }
    recent = recent or seed
    try:
        recent.prepare_recent_conversation_paths(recent_targets)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        recent.recent_conversation_error = str(exc)
    return _WorktreeContext(
        records=record_tuple,
        trees=trees,
        locked=locked,
        protections=shared,
        protected_paths=msa_delete.prepare_protected_paths(shared),
        busy_branches=msa_worktree_salvage.busy_branches(root / ".task-data/_scratch"),
        roots=roots,
        aliases=aliases,
        states_by_path=states,
        states_by_target=states_by_target,
        worktree_list=worktree_list,
        worktree_entries=worktree_entries,
        path_index=path_index,
        recent_conversation_paths=set(recent.recent_conversation_paths),
        recent_conversation_targets=set(recent._recent_conversation_targets),  # pyright: ignore[reportPrivateUsage]
        recent_conversation_error=recent.recent_conversation_error,
    )


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(os.path.normpath(str(left))) == os.path.normcase(
        os.path.normpath(str(right))
    )


def _worktree_state_fingerprint(
    path: Path,
    head: str | None,
    branch: str | None,
    lock_reason: str | None,
    *,
    recent: bool,
    recent_error: str | None,
    busy_branch: bool,
) -> str | None:
    """Fingerprint a worktree's visible state without running its slow Git status."""
    try:
        root_info = path.lstat()
        digest = hashlib.sha256()
        digest.update(
            json.dumps(
                [str(path), head, branch, lock_reason, recent, recent_error, busy_branch],
                ensure_ascii=False,
                separators=(",", ":"),
            ).encode("utf-8")
        )
        digest.update(
            json.dumps(
                [root_info.st_mode, root_info.st_dev, root_info.st_ino, root_info.st_mtime_ns],
                separators=(",", ":"),
            ).encode("ascii")
        )
        if not stat.S_ISDIR(root_info.st_mode):
            return None
        pending = [path]
        while pending:
            directory = pending.pop()
            with os.scandir(directory) as entries:
                ordered = sorted(entries, key=lambda entry: os.fsencode(entry.name))
                for entry in ordered:
                    if directory == path and entry.name == ".git":
                        continue
                    info = entry.stat(follow_symlinks=False)
                    encoded_name = os.fsencode(entry.name)
                    digest.update(len(encoded_name).to_bytes(8, "big"))
                    digest.update(encoded_name)
                    digest.update(
                        json.dumps(
                            [
                                info.st_mode,
                                info.st_dev,
                                info.st_ino,
                                info.st_size,
                                info.st_mtime_ns,
                                info.st_ctime_ns,
                            ],
                            separators=(",", ":"),
                        ).encode("ascii")
                    )
                    if stat.S_ISDIR(info.st_mode):
                        pending.append(Path(entry.path))
        return digest.hexdigest()
    except OSError:
        return None


def _worktree_state_fingerprints(
    records: Sequence[tuple[Path, str | None]],
    *,
    main_checkout: Path,
    record_details: Mapping[str, Mapping[str, str]],
    extras_by_path: Mapping[str, Mapping[str, object]],
    protected: msa_delete.ProtectionSnapshot,
    reuse_context_available: bool,
    worker_count: int = WORKTREE_FINGERPRINT_WORKERS,
) -> dict[str, str | None]:
    """Compute the same per-worktree fingerprints with bounded I/O parallelism."""
    if worker_count < 1:
        raise ValueError("worktree fingerprint worker count must be positive")
    prepared_protected_paths = msa_delete.prepare_protected_paths(protected)

    def fingerprint(record: tuple[Path, str | None]) -> tuple[str, str | None]:
        path, lock_reason = record
        key = os.path.normpath(str(path))
        details = record_details.get(key, {})
        extras = extras_by_path.get(key, {})
        recent_error = extras.get("recent_error")
        if not isinstance(recent_error, str):
            recent_error = None
        can_fingerprint = (
            reuse_context_available
            and not _same_path(path, main_checkout)
            and lock_reason is None
            and msa_delete.protected_overlap(path, protected, prepared_protected_paths) is None
        )
        if not can_fingerprint:
            return key, None
        return key, _worktree_state_fingerprint(
            path,
            details.get("HEAD"),
            details.get("branch"),
            lock_reason,
            recent=extras.get("recent") is True,
            recent_error=recent_error,
            busy_branch=extras.get("busy_branch") is True,
        )

    if not records:
        return {}
    result: dict[str, str | None] = {}
    max_workers = min(worker_count, len(records))
    with ThreadPoolExecutor(
        max_workers=max_workers, thread_name_prefix="msa-worktree-fingerprint"
    ) as pool:
        for number, (key, value) in enumerate(pool.map(fingerprint, records), start=1):
            result[key] = value
            if number % 50 == 0 or number == len(records):
                print(
                    f"msa_reclaim_plan: fingerprints {number}/{len(records)}",
                    file=sys.stderr,
                    flush=True,
                )
    return result


def _worktree_reuse_context(
    runtime: msa_delete.Runtime,
    records: Sequence[tuple[Path, str | None]],
    protected: msa_delete.ProtectionSnapshot,
    *,
    runner: Runner,
    now_epoch: float,
    recent: msa_delete.DeleteManager | None = None,
) -> tuple[str | None, dict[str, dict[str, object]]]:
    """Capture changing global inputs and per-worktree recent-use flags for safe reuse."""
    root = runtime.main_checkout or runtime.repo
    remote_refs = runner(
        [
            "git",
            "-C",
            str(root),
            "for-each-ref",
            "--format=%(refname) %(objectname)",
            "refs/remotes",
        ],
        cwd=root,
        timeout=60,
    )
    if remote_refs.returncode != 0:
        return None, {}

    targets = [
        str(path.expanduser().absolute())
        for path, _ in records
        if not _same_path(path, root)
    ]
    manager = recent or msa_delete.DeleteManager(runtime)
    manager.prepare_recent_conversation_paths(targets, now_ns=int(now_epoch * 1_000_000_000))
    busy = msa_worktree_salvage.busy_branches(root / ".task-data" / "_scratch")
    context = {
        "paths": sorted(str(path) for path, _ in records),
        "remote_refs": sorted(line for line in remote_refs.stdout.splitlines() if line.strip()),
        "protected_paths": sorted(
            [str(value.path), value.source, value.container] for value in protected.paths
        ),
        "labels": sorted(protected.labels),
        "open_pr_branches": sorted(protected.open_pr_branches),
        "gh_error": protected.gh_error,
        "protection_errors": list(protected.errors),
        "protected_worktrees": [
            [
                str(value.path),
                value.head,
                value.branch,
                value.dirty,
                value.unpushed,
                value.state_error,
                list(value.ignored_artifacts),
            ]
            for value in protected.worktrees
        ],
        "busy_branches": sorted(busy),
        "recent_error": manager.recent_conversation_error,
    }
    safe_context = json.loads(json.dumps(context, ensure_ascii=False))
    digest = hashlib.sha256(
        json.dumps(safe_context, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode(
            "utf-8"
        )
    ).hexdigest()
    per_path: dict[str, dict[str, object]] = {}
    for path, _ in records:
        normalized = os.path.normpath(str(path))
        per_path[normalized] = {
            "recent": str(path.expanduser().absolute()) in manager.recent_conversation_paths,
            "recent_error": manager.recent_conversation_error,
            "busy_branch": next(
                (branch in busy for candidate, branch in records if candidate == path and branch),
                False,
            ),
        }
    return digest, per_path


def _previous_worktree_items(
    previous_plan: JsonObject | None,
) -> tuple[str | None, dict[str, JsonObject]]:
    if previous_plan is None:
        return None, {}
    context = previous_plan.get("worktree_reuse_context")
    if not isinstance(context, str):
        return None, {}
    items = {
        os.path.normpath(str(item["path"])): item
        for item in _object_list(previous_plan.get("items", []))
        if isinstance(item.get("path"), str)
        and isinstance(item.get("state_fingerprint"), str)
        and item.get("category") in WORKTREE_CATEGORIES
    }
    return context, items


def _reusable_worktree_item(
    previous_item: JsonObject | None,
    fingerprint: str | None,
    *,
    previous_context: str | None,
    current_context: str | None,
) -> JsonObject | None:
    if (
        previous_item is None
        or fingerprint is None
        or previous_context is None
        or previous_context != current_context
        or previous_item.get("category") == "ERROR"
        or previous_item.get("state_fingerprint") != fingerprint
    ):
        return None
    return dict(previous_item)


def _reason_category(reasons: Sequence[str]) -> str:
    text = " ".join(reasons).casefold()
    if any(token in text for token in ("recent", "近期", "48 hours", "48 小時", "run guard")):
        return "RECENT"
    if "ignored" in text or "忽略" in text:
        return "IGNORED_ARTIFACTS"
    if "open pr" in text or "開啟中的 pr" in text or "開啟中 pr" in text:
        return "OPEN_PR"
    if "unpushed" in text or "未推送" in text:
        return "UNPUSHED"
    if "dirty" in text or "未提交" in text or "uncommitted" in text:
        return "DIRTY_NOT_SALVAGEABLE"
    return "ERROR"


def classify_worktrees(
    records: Sequence[tuple[Path, str | None]],
    *,
    main_checkout: Path,
    protected: msa_delete.ProtectionSnapshot,
    delete_preview: DecisionFor,
    salvage_preview: JsonObject,
    salvage_complete: bool = True,
    salvage_errors: dict[str, str] | None = None,
    private_size: PrivateSizeFor = lambda _path: None,
    state_fingerprints: dict[str, str | None] | None = None,
    worktree_heads: dict[str, str | None] | None = None,
) -> list[JsonObject]:
    """Return exactly one worktree category for each porcelain record."""
    prepared = msa_delete.prepare_protected_paths(protected)
    candidates = _object_list(salvage_preview.get("candidates", []))
    candidate_paths = {
        os.path.normpath(value)
        for item in candidates
        if isinstance((value := item.get("path")), str)
    }
    kept_reasons = salvage_preview.get("kept", {})
    items: list[JsonObject] = []
    for index, (path, lock_reason) in enumerate(records, start=1):
        if index == 1 or index % 5 == 0:
            print(
                f"msa_reclaim_plan: worktree assessment {index}/{len(records)}",
                file=sys.stderr,
                flush=True,
            )
        reason: str
        decision: msa_delete.Decision | None = None
        if _same_path(path, main_checkout):
            category, reason = "PROTECTED", "primary checkout"
        elif lock_reason is not None:
            category, reason = "LOCKED", f"git worktree lock: {lock_reason or '(no reason)'}"
        else:
            overlap = msa_delete.protected_overlap(path, protected, prepared)
            if overlap is not None:
                category, reason = "PROTECTED", f"protected by {overlap.source}: {overlap.path}"
            elif protected.errors or protected.gh_error:
                category = "ERROR"
                reason = "; ".join([*protected.errors, protected.gh_error or ""])
            else:
                try:
                    decision = delete_preview(path)
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                    category, reason = "ERROR", f"msa_delete preview failed: {exc}"
                else:
                    reason = decision.reason
                    if decision.allowed:
                        category = "DELETE_NOW"
                    elif salvage_errors and os.path.normpath(str(path)) in salvage_errors:
                        category = "ERROR"
                        reason = f"{salvage_errors[os.path.normpath(str(path))]}; {reason}"
                    elif os.path.normpath(str(path)) in candidate_paths:
                        category = "SALVAGE_NOW"
                        reason = "salvage preview candidate; " + reason
                    elif not salvage_complete:
                        category = "ERROR"
                        reason = "salvage preview source failed; " + reason
                    else:
                        raw_kept: object = (
                            cast(JsonObject, kept_reasons).get(str(path), [])
                            if isinstance(kept_reasons, dict)
                            else []
                        )
                        salvage_reasons = (
                            [str(value) for value in cast(list[object], raw_kept)]
                            if isinstance(raw_kept, list)
                            else []
                        )
                        category = _reason_category([reason, *salvage_reasons])
                        if salvage_reasons:
                            reason = "; ".join([reason, *salvage_reasons])

        decision_size = decision.size_bytes if decision is not None else None
        logical_bytes = decision_size
        if category == "SALVAGE_NOW":
            candidate = next(
                (
                    item
                    for item in candidates
                    if isinstance(item.get("path"), str)
                    and _same_path(Path(cast(str, item.get("path"))), path)
                ),
                None,
            )
            if candidate is not None and isinstance(candidate.get("size"), int):
                logical_bytes = candidate["size"]
        private_bytes = private_size(path) if category in {"DELETE_NOW", "SALVAGE_NOW"} else None
        items.append(
            {
                "path": str(path),
                "category": category,
                "reason": reason,
                "logical_bytes": logical_bytes,
                "private_bytes": private_bytes,
                "data_source": (
                    "git worktree list; msa_delete preview; msa_worktree_salvage preview"
                ),
                "state_fingerprint": (
                    state_fingerprints.get(os.path.normpath(str(path)))
                    if state_fingerprints is not None
                    else None
                ),
                "head": (
                    worktree_heads.get(os.path.normpath(str(path)))
                    if worktree_heads is not None
                    else None
                ),
            }
        )
    return items


def _annotate_item_identity(
    items: Sequence[JsonObject], *, worktree_heads: dict[str, str | None]
) -> None:
    """Capture the path identity the ledger must recheck before listing an item."""
    for item in items:
        raw_path = item.get("path")
        path = Path(raw_path) if isinstance(raw_path, str) else None
        kind: str | None = None
        mtime_ns: int | None = None
        if path is not None:
            try:
                metadata = path.lstat()
            except OSError:
                pass
            else:
                if stat.S_ISLNK(metadata.st_mode):
                    kind = "symlink"
                elif stat.S_ISREG(metadata.st_mode):
                    kind = "file"
                elif stat.S_ISDIR(metadata.st_mode):
                    kind = "directory"
                else:
                    kind = "other"
                mtime_ns = metadata.st_mtime_ns
        item["path_kind"] = kind
        item["path_mtime_ns"] = mtime_ns
        if item.get("category") in WORKTREE_CATEGORIES and path is not None:
            item["head"] = worktree_heads.get(os.path.normpath(str(path)))


def _salvage_preview_parallel(
    runtime: msa_delete.Runtime,
    paths: Sequence[Path],
    *,
    context: _WorktreeContext,
    worker_count: int = SALVAGE_PREVIEW_WORKERS,
    timeout: int = SALVAGE_PREVIEW_TIMEOUT_SECONDS,
) -> tuple[JsonObject, dict[str, str]]:
    """Assess salvage targets concurrently while preserving per-target outcomes."""
    if worker_count < 1 or timeout < 1:
        raise ValueError("salvage preview limits must be positive")
    requested = list(dict.fromkeys(paths))
    if not requested:
        return {"candidates": [], "kept": {}}, {}

    root = runtime.main_checkout or runtime.repo
    trees = list(context.trees)
    locked = context.locked
    if not trees:
        raise RuntimeError("no worktrees")
    protections = context.protections
    if protections.errors or protections.gh_error:
        raise RuntimeError(f"protection checks failed: {protections.errors} {protections.gh_error}")
    protected_paths = context.protected_paths
    busy = context.busy_branches
    aliases = context.aliases
    roots = context.roots

    def assess(path: Path) -> tuple[JsonObject | None, list[str] | None]:
        if path == root or not any(path.is_relative_to(candidate_root) for candidate_root in roots):
            return None, None
        if path not in trees or path not in aliases:
            return None, ["worktree unavailable"]
        if path in locked:
            return None, [f"{msa_worktree_salvage.LOCKED_REASON_PREFIX}{locked[path]}"]
        original = _PreparedWorktreeDeleteManager(runtime, context)
        reviewer = msa_worktree_salvage.ReviewManager(runtime, protections)
        reviewer.recent_conversation_paths = set(context.recent_conversation_paths)
        reviewer._recent_conversation_targets = set(  # pyright: ignore[reportPrivateUsage]
            context.recent_conversation_targets
        )
        reviewer.recent_conversation_error = context.recent_conversation_error
        return msa_worktree_salvage.assess_worktree(
            runtime,
            path,
            source=root,
            trees=trees,
            aliases=aliases,
            protections=protections,
            protected_paths=protected_paths,
            busy=busy,
            roots=roots,
            original=original,
            reviewer=reviewer,
        )

    candidates: list[JsonObject] = []
    kept: JsonObject = {}
    errors: dict[str, str] = {}
    started_at: dict[object, float] = {}
    last_reported = 0
    with ThreadPoolExecutor(
        max_workers=min(worker_count, len(requested)), thread_name_prefix="msa-salvage"
    ) as pool:
        futures = {pool.submit(assess, path): path for path in requested}
        started_at.update({future: time.monotonic() for future in futures})
        pending = set(futures)
        completed = 0
        while pending:
            finished, _ = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
            now = time.monotonic()
            for future in finished:
                path = futures[future]
                pending.remove(future)
                try:
                    candidate, reasons = future.result()
                except (OSError, ValueError, RuntimeError, subprocess.SubprocessError) as exc:
                    errors[os.path.normpath(str(path))] = f"salvage target check failed: {exc}"
                else:
                    if reasons:
                        kept[str(path)] = reasons
                    if candidate is not None:
                        candidates.append(
                            {"path": candidate["path"], "size": candidate["size"]}
                        )
                completed += 1
            for future in tuple(pending):
                if now - started_at[future] >= timeout:
                    path = futures[future]
                    errors[os.path.normpath(str(path))] = (
                        f"salvage target check timed out after {timeout} seconds"
                    )
                    pending.remove(future)
                    completed += 1
            if completed != last_reported and completed and (
                completed == 1 or completed % 10 == 0 or completed == len(requested)
            ):
                print(
                    f"msa_reclaim_plan: salvage targets {completed}/{len(requested)}",
                    file=sys.stderr,
                    flush=True,
                )
                last_reported = completed
    return {"candidates": candidates, "kept": kept}, errors


def _worktree_delete_results(
    records: Sequence[tuple[Path, str | None]],
    *,
    runtime: msa_delete.Runtime,
    protected: msa_delete.ProtectionSnapshot,
    delete_preview: DecisionFor,
    worker_count: int = 1,
) -> tuple[dict[str, msa_delete.Decision | Exception], list[Path]]:
    """Cache deletion previews and select only blocked salvage candidates."""
    if worker_count < 1:
        raise ValueError("worktree delete worker count must be positive")
    results: dict[str, msa_delete.Decision | Exception] = {}
    if protected.errors or protected.gh_error:
        return results, []

    prepared = msa_delete.prepare_protected_paths(protected)
    source = (runtime.main_checkout or runtime.repo).resolve()
    roots = msa_worktree_salvage.candidate_roots(runtime)
    eligible: list[Path] = []
    for path, lock_reason in records:
        if _same_path(path, source) or lock_reason is not None:
            continue
        if msa_delete.protected_overlap(path, protected, prepared) is not None:
            continue
        eligible.append(path)

    def evaluate(path: Path) -> msa_delete.Decision | Exception:
        try:
            return delete_preview(path)
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            return exc

    decisions: dict[str, msa_delete.Decision | Exception] = {}
    if eligible:
        with ThreadPoolExecutor(
            max_workers=min(worker_count, len(eligible)), thread_name_prefix="msa-delete-preview"
        ) as pool:
            futures = {pool.submit(evaluate, path): path for path in eligible}
            started_at = {future: time.monotonic() for future in futures}
            pending = set(futures)
            completed = 0
            last_reported = 0
            while pending:
                finished, _ = wait(pending, timeout=0.25, return_when=FIRST_COMPLETED)
                now = time.monotonic()
                for future in finished:
                    path = futures[future]
                    pending.remove(future)
                    try:
                        decisions[os.path.normpath(str(path))] = future.result()
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                        decisions[os.path.normpath(str(path))] = exc
                    completed += 1
                for future in tuple(pending):
                    if now - started_at[future] >= WORKTREE_DELETE_TIMEOUT_SECONDS:
                        path = futures[future]
                        decisions[os.path.normpath(str(path))] = TimeoutError(
                            f"worktree delete preview timed out after "
                            f"{WORKTREE_DELETE_TIMEOUT_SECONDS} seconds"
                        )
                        pending.remove(future)
                        completed += 1
                if completed != last_reported and completed and (
                    completed == 1 or completed % 25 == 0 or completed == len(eligible)
                ):
                    print(
                        f"msa_reclaim_plan: worktree delete previews {completed}/{len(eligible)}",
                        file=sys.stderr,
                        flush=True,
                    )
                    last_reported = completed

    salvage_targets: list[Path] = []
    for path in eligible:
        key = os.path.normpath(str(path))
        decision = decisions[key]
        if isinstance(decision, Exception):
            results[key] = decision
            continue
        results[key] = decision
        if not decision.allowed and any(path.is_relative_to(root) for root in roots):
            salvage_targets.append(path)
    return results, salvage_targets


def _independent_worktree_delete_preview(
    runtime: msa_delete.Runtime,
    context: _WorktreeContext,
) -> DecisionFor:
    """Create isolated managers backed by one precomputed read-only worktree snapshot."""
    def evaluate(path: Path) -> msa_delete.Decision:
        manager = _PreparedWorktreeDeleteManager(runtime, context)
        return manager.evaluate(str(path))

    return evaluate


def _private_size(path: Path) -> int | None:
    try:
        return private_size_for_path(path)
    except (OSError, ValueError, RuntimeError, subprocess.SubprocessError):
        return None


def _clone_task_code(path: str, scratch_root: Path) -> str | None:
    try:
        relative = Path(path).relative_to(scratch_root)
    except ValueError:
        return None
    return relative.parts[0] if relative.parts else None


def _unknown_clones(report: JsonObject, scratch_root: Path) -> list[JsonObject]:
    items: list[JsonObject] = []
    raw_items = report.get("items", [])
    if not isinstance(raw_items, list):
        raise RuntimeError("holders output is missing its items list")
    for value in _object_list(cast(object, raw_items)):
        if value.get("status") != "UNKNOWN":
            continue
        path = value.get("path")
        if not isinstance(path, str):
            raise RuntimeError("UNKNOWN clone has no path")
        raw_errors = value.get("errors", [])
        errors = (
            [str(item) for item in cast(list[object], raw_errors)]
            if isinstance(raw_errors, list)
            else []
        )
        size = value.get("clone_size_bytes")
        items.append(
            {
                "path": path,
                "category": "CLONE_UNKNOWN",
                "reason": "; ".join(errors)
                or "holder status is UNKNOWN; excluded from deletion list",
                "logical_bytes": size if isinstance(size, int) else None,
                "private_bytes": None,
                "data_source": "msa_scratch_clone_guard holders",
                "holder": value.get("holder"),
                "version": value.get("source_version"),
                "task_code": _clone_task_code(path, scratch_root),
            }
        )
    return items


def _scratch_top_dirs(scratch_root: Path) -> list[Path]:
    try:
        with os.scandir(scratch_root) as entries:
            return sorted(
                (Path(entry.path) for entry in entries if entry.is_dir(follow_symlinks=False)),
                key=lambda path: path.name.casefold(),
            )
    except OSError as exc:
        raise RuntimeError(f"cannot enumerate _scratch: {exc}") from exc


def _scratch_metadata(path: Path) -> tuple[float, bool, str | None, bool, bool]:
    """Return descendant metadata and any reason the parent scratch is protected."""
    root_info = path.lstat()
    if stat.S_ISLNK(root_info.st_mode):
        raise OSError(f"symlink prevents complete scratch inspection: {path}")
    newest = root_info.st_mtime
    has_database = False
    protection_reason: str | None = None

    legacy_clone = False
    has_links = False
    pending = [path]
    while pending:
        directory = pending.pop()
        before = directory.lstat()
        if not stat.S_ISDIR(before.st_mode):
            raise OSError(f"scratch directory changed during inspection: {directory}")
        with os.scandir(directory) as entries:
            for entry in entries:
                info = entry.stat(follow_symlinks=False)
                if stat.S_ISLNK(info.st_mode):
                    raise OSError(f"symlink prevents complete scratch inspection: {entry.path}")
                newest = max(newest, info.st_mtime)
                folded = entry.name.casefold()
                if stat.S_ISDIR(info.st_mode):
                    pending.append(Path(entry.path))
                    if folded.startswith(".msa-") and "clone" in folded:
                        legacy_clone = True
                elif info.st_nlink > 1:
                    has_links = True
                if folded.endswith(DATABASE_SUFFIXES):
                    has_database = True
                if folded == "merge_pending.json":
                    protection_reason = "contains MERGE_PENDING.json"
                elif folded == ".git" and directory != path:
                    protection_reason = "contains nested Git metadata/worktree"
        after = directory.lstat()
        if not os.path.samestat(before, after) or before.st_ctime_ns != after.st_ctime_ns:
            raise OSError(f"scratch directory changed during inspection: {directory}")
    return newest, has_database, protection_reason, legacy_clone, has_links


def _scratch_du(runner: Runner, path: Path, root: Path) -> tuple[int | None, str | None]:
    try:
        result = runner(["du", "-sk", str(path)], cwd=root, timeout=20)
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    if result.returncode != 0:
        return (
            None,
            result.stderr.strip() or result.stdout.strip() or f"du exited {result.returncode}",
        )
    fields = result.stdout.split(maxsplit=1)
    if not fields or not fields[0].isdecimal():
        return None, "du returned an invalid size"
    return int(fields[0]) * 1024, None


def _scratch_batch_sizes(
    runner: Runner, paths: Sequence[Path], root: Path
) -> dict[Path, tuple[int | None, str | None]]:
    """Use one du per group. Any ambiguity keeps every path in that group."""
    if len(paths) == 1:
        return {paths[0]: _scratch_du(runner, paths[0], root)}
    try:
        result = runner(["du", "-sk", *map(str, paths)], cwd=root, timeout=20)
        if result.returncode or result.stderr:
            raise ValueError(result.stderr.strip() or f"du exited {result.returncode}")
        sizes: dict[Path, tuple[int | None, str | None]] = {}
        for line in result.stdout.splitlines():
            size, tab, name = line.partition("\t")
            if not tab or not size.strip().isdecimal() or Path(name) in sizes:
                raise ValueError("ambiguous du output")
            sizes[Path(name)] = (int(size) * 1024, None)
        if sizes.keys() != set(paths):
            raise ValueError("du returned a different set of paths")
        return sizes
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        return dict.fromkeys(paths, (None, str(exc)))


def _scratch_infra_reasons(root: Path, output_dir: Path) -> dict[str, str]:
    reasons = dict(SCRATCH_INFRA_NAMES)
    try:
        output_name = output_dir.relative_to(root / ".task-data" / "_scratch").parts[0]
        reasons[output_name] = "this msa_reclaim_plan output directory"
    except (ValueError, IndexError):
        pass

    # Pick up other tools that pin an output directory directly below _scratch.
    pattern = re.compile(r"(?:\.task-data/)?_scratch/([A-Za-z0-9_.-]+)")
    tools_root = root / "tools"
    if tools_root.is_dir():
        for source in sorted(tools_root.glob("*.py")):
            try:
                text = source.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for match in pattern.finditer(text):
                name = match.group(1)
                if name not in {"", "_scratch"}:
                    reasons.setdefault(
                        name, f"hard-coded _scratch path in {source.relative_to(root)}"
                    )
    return reasons


def _path_under(path: Path, parent: Path) -> bool:
    try:
        path.relative_to(parent)
        return True
    except ValueError:
        return False


def _holder_scratch_names(report: JsonObject, scratch_root: Path) -> set[str]:
    names: set[str] = set()
    for item in _object_list(report.get("items", [])):
        path = item.get("path")
        if not isinstance(path, str):
            continue
        candidate = Path(path)
        if _path_under(candidate, scratch_root) and candidate != scratch_root:
            names.add(candidate.relative_to(scratch_root).parts[0].casefold())
    return names


def _claim_data(
    runner: Runner, root: Path, scratch_root: Path, *, now_epoch: float
) -> tuple[dict[str, list[str]], str | None]:
    """Find recent, unfinished run-guard claims by their normalized output root."""
    owners: list[tuple[Path, JsonObject, float]] = []
    guard_roots = sorted(scratch_root.glob("run-guard-*"))
    try:
        for guard_root in guard_roots:
            if guard_root.is_symlink() or not guard_root.is_dir():
                continue
            for current, directories, files in os.walk(guard_root, topdown=True, followlinks=False):
                current_path = Path(current)
                directories[:] = [
                    name for name in directories if not (current_path / name).is_symlink()
                ]
                if "owner.json" not in files:
                    continue
                owner_path = current_path / "owner.json"
                value = _object(
                    _parse_json(owner_path.read_text(encoding="utf-8"), str(owner_path)),
                    str(owner_path),
                )
                created = value.get("created_at")
                if isinstance(created, str):
                    created_epoch = datetime.fromisoformat(created).timestamp()
                else:
                    created_epoch = owner_path.stat().st_mtime
                owners.append((owner_path, value, created_epoch))
    except (OSError, ValueError, RuntimeError) as exc:
        return {}, f"run-guard owner scan failed: {exc}"

    fresh = [entry for entry in owners if entry[2] >= now_epoch - 7 * 24 * 60 * 60]
    branches = {
        str(owner["branch"])
        for _path, owner, _created in fresh
        if isinstance(owner.get("branch"), str) and owner.get("branch")
    }
    refs: dict[str, str] = {}
    merges: list[tuple[str, str, int]] = []
    if branches:
        ref_result = runner(
            ["git", "for-each-ref", "--format=%(refname)%00%(objectname)", "refs/remotes/origin"],
            cwd=root,
            timeout=60,
        )
        merge_result = runner(
            [
                "git",
                "log",
                "--first-parent",
                "--merges",
                "--format=%P%x00%ct",
                "refs/remotes/origin/main",
            ],
            cwd=root,
            timeout=60,
        )
        if ref_result.returncode == 0:
            for line in ref_result.stdout.splitlines():
                name, separator, commit = line.partition("\0")
                if separator:
                    refs[name] = commit
        if merge_result.returncode == 0:
            for line in merge_result.stdout.splitlines():
                parents_text, separator, timestamp = line.partition("\0")
                parents = parents_text.split()
                if separator and len(parents) == 2:
                    try:
                        merges.append((parents[0], parents[1], int(timestamp)))
                    except ValueError:
                        continue

    done_codes = {
        (guard_root / child.name).name
        for guard_root in guard_roots
        if guard_root.is_dir() and not guard_root.is_symlink()
        for child in guard_root.iterdir()
        if (child / "DONE").exists() and child.is_dir() and not child.is_symlink()
    }
    by_scratch: dict[str, list[str]] = {}
    for owner_path, owner, created_epoch in fresh:
        normalized = owner.get("output_root_normalized")
        if not isinstance(normalized, str) or not normalized:
            continue
        parts = Path(normalized).parts
        if not parts or Path(normalized).is_absolute() or ".." in parts:
            return {}, f"invalid output_root_normalized in {owner_path}"
        code = owner.get("code")
        is_done = (owner_path.parent / "DONE").exists() or (
            isinstance(code, str) and code in done_codes
        )
        branch = owner.get("branch")
        if not is_done and isinstance(branch, str):
            branch_tip = refs.get(f"refs/remotes/origin/{branch}")
            if branch_tip:
                is_done = any(
                    second_parent == branch_tip and committed_at > created_epoch
                    for _first_parent, second_parent, committed_at in merges
                )
        if not is_done:
            label = str(code) if isinstance(code, str) else owner_path.parent.name
            by_scratch.setdefault(parts[0].casefold(), []).append(label)
    return by_scratch, None


def _scratch_references(
    root: Path, scratch_root: Path, names: set[str], *, cutoff_epoch: float
) -> tuple[dict[str, str], str | None]:
    references: dict[str, str] = {}
    try:
        protected_file = root / "tools/protected_paths.txt"
        protected_lines = protected_file.read_text(encoding="utf-8").splitlines()
        for name in names:
            if any(name in line.casefold() for line in protected_lines):
                references[name] = "name or path appears in tools/protected_paths.txt"

        recent_files: list[Path] = []
        next_rounds = sorted(scratch_root.glob("next-round-*"))
        for directory in next_rounds:
            if directory.is_symlink() or not directory.is_dir():
                continue
            for current, directories, files in os.walk(directory, followlinks=False):
                current_path = Path(current)
                directories[:] = [
                    value for value in directories if not (current_path / value).is_symlink()
                ]
                for filename in files:
                    file_path = current_path / filename
                    if file_path.suffix.casefold() not in {
                        ".md",
                        ".txt",
                        ".prompt",
                    } and not file_path.name.casefold().startswith("prompt"):
                        continue
                    if file_path.stat().st_mtime >= cutoff_epoch:
                        recent_files.append(file_path)
        for base_name in ("src", "tools", "config"):
            scan_root = root / base_name
            if not scan_root.is_dir():
                continue
            for current, directories, files in os.walk(scan_root, followlinks=False):
                current_path = Path(current)
                directories[:] = [
                    value for value in directories if not (current_path / value).is_symlink()
                ]
                for filename in files:
                    file_path = current_path / filename
                    if file_path.stat().st_mtime >= cutoff_epoch:
                        recent_files.append(file_path)
        pending = names.difference(references)
        # Literal matching also catches overlapping names that a single
        # leftmost-longest regex match would hide. Consume each source once.
        for source in recent_files:
            if not pending:
                break
            content = source.read_text(encoding="utf-8", errors="replace").casefold()
            found = {name for name in pending if name in content}
            for name in found:
                references[name] = f"referenced by recent file {source.relative_to(root)}"
            pending.difference_update(found)
        return references, None
    except (OSError, ValueError, re.error) as exc:
        return {}, f"scratch reference scan failed: {exc}"


def _scratch_open_paths(
    runner: Runner, root: Path, output_dir: Path
) -> tuple[set[str], str | None]:
    sentinel = output_dir / ".msa-reclaim-lsof-sentinel"
    try:
        with sentinel.open("x", encoding="utf-8"):
            pass
        with sentinel.open("r", encoding="utf-8"):
            result = runner(
                ["lsof", "-nP", "-w", "-F", "pn", "-u", str(os.getuid())],
                cwd=root,
                timeout=60,
            )
    except (OSError, subprocess.SubprocessError) as exc:
        return set(), f"lsof per-user coverage failed: {exc}"
    sentinel_real = os.path.realpath(sentinel)
    fields = [line[1:] for line in result.stdout.splitlines() if line.startswith("n")]
    if result.returncode != 0 or result.stderr or sentinel_real not in fields:
        detail = (
            result.stderr.strip()
            or f"lsof exit={result.returncode}; sentinel visible={sentinel_real in fields}"
        )
        return set(), f"lsof per-user coverage failed: {detail}"
    return {os.path.normpath(value) for value in fields if value}, None


def classify_scratch(
    scratch_root: Path,
    *,
    output_dir: Path,
    root: Path,
    runner: Runner,
    holders_report: JsonObject | Callable[[], JsonObject],
    now_epoch: float,
    worker_count: int = SCRATCH_INSPECTION_WORKERS,
    paths: list[Path] | None = None,
    recent_conversation_paths: set[str] | None = None,
    recent_conversation_error: str | None = None,
    timings: dict[str, float] | None = None,
    recent_lookup: Callable[[], msa_delete.DeleteManager] | None = None,
) -> tuple[list[JsonObject], list[dict[str, str]]]:
    """Classify each top-level scratch directory exactly once, without changing it."""
    if worker_count < 1:
        raise ValueError("scratch worker count must be positive")
    paths = paths if paths is not None else _scratch_top_dirs(scratch_root)
    recent_paths = {
        os.path.normpath(str(Path(value).expanduser().absolute()))
        for value in (recent_conversation_paths or set())
    }
    names = {path.name.casefold() for path in paths}
    infra = {
        name.casefold(): reason for name, reason in _scratch_infra_reasons(root, output_dir).items()
    }
    clone_names: set[str] = set()
    measurements: list[
        tuple[float | None, bool, str | None, int | None, str | None, str | None] | None
    ] = [None] * len(paths)
    if paths:
        worker_count = min(worker_count, len(paths))
        metadata: dict[Path, tuple[float, bool, str | None]] = {}
        indices = {path: index for index, path in enumerate(paths)}
        batch: list[Path] = []
        with ThreadPoolExecutor(max_workers=worker_count, thread_name_prefix="msa-scratch") as pool:
            futures = {pool.submit(_scratch_metadata, path): path for path in paths}
            groups: list[list[Path]] = []
            for completed, future in enumerate(as_completed(futures), start=1):
                path = futures[future]
                try:
                    newest, has_db, protection, legacy, links = future.result()
                except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                    measurements[indices[path]] = (None, False, None, None, None, str(exc))
                    continue
                metadata[path] = newest, has_db, protection
                if legacy:
                    clone_names.add(path.name.casefold())
                # du counts hard links only once across operands. Keep those
                # directories independent, as well as non-line-safe names.
                if links or len(paths) < 32 or any(c in str(path) for c in "\t\r\n"):
                    groups.append([path])
                else:
                    batch.append(path)
                    if len(batch) == 32:
                        groups.append(batch)
                        batch = []
                if completed == 1 or completed % 100 == 0 or completed == len(paths):
                    print(
                        f"msa_reclaim_plan: scratch assessment {completed}/{len(paths)}",
                        file=sys.stderr,
                        flush=True,
                    )
            if batch:
                groups.append(batch)
            size_jobs = [pool.submit(_scratch_batch_sizes, runner, group, root) for group in groups]
            for job in as_completed(size_jobs):
                for path, (size, error) in job.result().items():
                    measurements[indices[path]] = (*metadata[path], size, error, None)

    if recent_lookup is not None:
        recent = recent_lookup()
        recent_paths = set(recent.recent_conversation_paths)
        recent_conversation_error = recent.recent_conversation_error
    report = holders_report() if callable(holders_report) else holders_report
    clone_names.update(_holder_scratch_names(report, scratch_root))
    reference_start = time.monotonic()
    claims, claim_error = _claim_data(runner, root, scratch_root, now_epoch=now_epoch)
    references, reference_error = _scratch_references(
        root, scratch_root, names, cutoff_epoch=now_epoch - 7 * 24 * 60 * 60
    )
    if timings is not None:
        timings["scratch_references_and_claims"] = round(time.monotonic() - reference_start, 3)
    open_paths, lsof_error = _scratch_open_paths(runner, root, output_dir)
    global_failures: list[dict[str, str]] = []
    for source, error in (
        ("scratch_claims", claim_error),
        ("scratch_references", reference_error),
        ("scratch_lsof", lsof_error),
        ("scratch_recent_conversations", recent_conversation_error),
    ):
        if error:
            global_failures.append({"source": source, "error": error})

    items: list[JsonObject] = []
    for index, path in enumerate(paths):
        measurement = measurements[index]
        if measurement is None:
            items.append(
                {
                    "path": str(path),
                    "category": "SCRATCH_UNKNOWN",
                    "reason": "scratch inspection did not return a result",
                    "logical_bytes": None,
                    "newest_mtime": None,
                    "task_code": None,
                }
            )
            continue
        newest, has_database, protection_reason, size, size_error, metadata_error = measurement
        if metadata_error is not None or newest is None:
            items.append(
                {
                    "path": str(path),
                    "category": "SCRATCH_UNKNOWN",
                    "reason": metadata_error or "cannot read directory metadata",
                    "logical_bytes": None,
                    "newest_mtime": None,
                    "task_code": None,
                }
            )
            continue
        git_metadata_error: str | None = None
        try:
            (path / ".git").lstat()
            has_git_metadata = True
        except FileNotFoundError:
            has_git_metadata = False
        except OSError as exc:
            has_git_metadata = False
            git_metadata_error = f"cannot inspect .git metadata: {exc}"
        task_codes = sorted(claims.get(path.name.casefold(), []))
        reason: str
        category: str
        if size_error is not None:
            category, reason, size = "SCRATCH_UNKNOWN", f"du failed: {size_error}", None
        elif recent_conversation_error is not None:
            category, reason = (
                "SCRATCH_UNKNOWN",
                f"recent conversation path check failed: {recent_conversation_error}",
            )
        elif lsof_error is not None:
            category, reason = "SCRATCH_UNKNOWN", lsof_error
        elif claim_error is not None:
            category, reason = "SCRATCH_UNKNOWN", claim_error
        elif reference_error is not None:
            category, reason = "SCRATCH_UNKNOWN", reference_error
        elif git_metadata_error is not None:
            category, reason = "SCRATCH_UNKNOWN", git_metadata_error
        elif protection_reason is not None:
            category, reason = "SCRATCH_REFERENCED", protection_reason
        elif path.name.casefold().startswith("run-guard-"):
            category, reason = "SCRATCH_INFRA", "run-guard owner and completion records"
        elif path.name.casefold().startswith("next-round-"):
            category, reason = "SCRATCH_INFRA", "next-round task list is retained infrastructure"
        elif path.name.casefold() in infra:
            category, reason = "SCRATCH_INFRA", infra[path.name.casefold()]
        elif path.name.casefold() in clone_names:
            category, reason = (
                "SCRATCH_CLONE",
                "contains a clone recognized by msa_scratch_clone_guard",
            )
        elif has_git_metadata:
            category, reason = (
                "SCRATCH_REFERENCED",
                "contains Git metadata; managed by the worktree list",
            )
        elif has_database:
            category, reason = (
                "SCRATCH_HAS_DATABASE",
                "contains a SQLite database or WAL/journal sidecar",
            )
        elif os.path.normpath(str(path.expanduser().absolute())) in recent_paths:
            category, reason = (
                "SCRATCH_ACTIVE",
                "within a recent 48-hour conversation working directory",
            )
        elif task_codes:
            category, reason = "SCRATCH_ACTIVE", "unfinished run-guard claim within the last 7 days"
        elif newest >= now_epoch - 7 * 24 * 60 * 60:
            category, reason = "SCRATCH_ACTIVE", "latest descendant mtime is within the last 7 days"
        elif path.name.casefold() in references:
            category, reason = "SCRATCH_REFERENCED", references[path.name.casefold()]
        elif any(
            value == str(path) or value.startswith(str(path) + os.sep) for value in open_paths
        ):
            category, reason = "SCRATCH_OPEN", "lsof found an open file below this directory"
        else:
            category, reason = (
                "SCRATCH_DELETE_NOW",
                "older than 7 days; no database, claim, reference, or open file",
            )
        items.append(
            {
                "path": str(path),
                "category": category,
                "reason": reason,
                "logical_bytes": size,
                "newest_mtime": datetime.fromtimestamp(newest, UTC).isoformat(timespec="seconds"),
                "task_code": ",".join(task_codes) if task_codes else None,
            }
        )
    return items, global_failures


def _holders_report(stdout: str) -> JsonObject:
    if not stdout.startswith("JSON\n") or "\nTABLE\n" not in stdout:
        raise RuntimeError("holders output did not contain the JSON section")
    payload = stdout[len("JSON\n") :].split("\nTABLE\n", maxsplit=1)[0]
    return _object(_parse_json(payload, "holders"), "holders")


def _main_comparison(runner: Runner, root: Path) -> JsonObject:
    head = _require_success(
        runner, ["git", "rev-parse", "HEAD"], cwd=root, source="checkout HEAD", timeout=30
    ).stdout.strip()
    local_origin = _require_success(
        runner,
        ["git", "rev-parse", "refs/remotes/origin/main"],
        cwd=root,
        source="local origin/main",
        timeout=30,
    ).stdout.strip()
    remote_output = _require_success(
        runner,
        ["git", "ls-remote", "origin", ORIGIN_MAIN_REF],
        cwd=root,
        source="remote main",
        timeout=60,
    ).stdout.strip()
    remote = remote_output.split(maxsplit=1)[0] if remote_output else ""
    if not remote:
        raise RuntimeError("remote main returned no commit")
    return {
        "checkout_head": head,
        "local_origin_main": local_origin,
        "remote_main": remote,
        "matches_remote_main": head == remote,
    }


def _retention_items(report: JsonObject) -> list[JsonObject]:
    rows = report.get("rows")
    if not isinstance(rows, list):
        raise RuntimeError("retention output is missing its rows list")
    items: list[JsonObject] = []
    for value in _object_list(cast(object, rows)):
        if value.get("action") != "DELETE":
            continue
        path = value.get("path")
        if not isinstance(path, str):
            raise RuntimeError("retention DELETE row has no path")
        items.append(
            {
                "path": path,
                "category": "BACKUP_DELETE_NOW",
                "reason": value.get("reason", "retention preview marked DELETE"),
                "logical_bytes": value.get("logical_bytes")
                if isinstance(value.get("logical_bytes"), int)
                else None,
                "private_bytes": value.get("private_bytes")
                if isinstance(value.get("private_bytes"), int)
                else None,
                "data_source": "msa_backup_retention --json",
            }
        )
    return items


def _clone_delete_items(
    report: JsonObject,
    private_size: PrivateSizeFor,
    *,
    scratch_root: Path,
    audit_path: Path,
    runtime: msa_delete.Runtime,
) -> list[JsonObject]:
    rows = report.get("items")
    if not isinstance(rows, list):
        raise RuntimeError("holders output is missing its items list")
    items: list[JsonObject] = []
    for value in _object_list(cast(object, rows)):
        if value.get("delete_candidate") is not True:
            continue
        assets = value.get("delete_assets")
        if not isinstance(assets, list):
            raise RuntimeError("clone deletion candidate has no assets list")
        for asset in cast(list[object], assets):
            if not isinstance(asset, str):
                raise RuntimeError("clone deletion candidate has a non-string path")
            is_clone = asset == value.get("path")
            merge_pending_reason, merge_pending_error = (
                msa_delete._merge_pending_guard_for_file(  # pyright: ignore[reportPrivateUsage]
                    Path(asset), scratch_root, audit_path, runtime
                )
            )
            safety_issue = merge_pending_reason or merge_pending_error
            items.append(
                {
                    "path": asset,
                    "category": "CLONE_UNKNOWN" if safety_issue else "CLONE_DELETE_NOW",
                    "reason": (
                        f"clone merge-pending check failed: {safety_issue}"
                        if safety_issue
                        else f"holders preview STATUS={value.get('status')}; "
                        f"holder={value.get('holder')}"
                    ),
                    "logical_bytes": (
                        value.get("clone_size_bytes") if is_clone and not safety_issue else None
                    ),
                    "private_bytes": private_size(Path(asset)) if not safety_issue else None,
                    "data_source": "msa_scratch_clone_guard holders delete list",
                    "holder": value.get("holder"),
                    "version": value.get("source_version"),
                }
            )
    return items


def count_categories(items: Sequence[JsonObject], categories: Sequence[str]) -> dict[str, int]:
    found = Counter(str(item.get("category")) for item in items)
    return {category: found.get(category, 0) for category in categories}


def owner_commands(
    *,
    root: Path,
    output_dir: Path,
    main: JsonObject,
    source_statuses: JsonObject,
    source_failures: Sequence[Mapping[str, object]],
    backup_count: int | None,
    clone_count: int | None,
    delete_count: int | None,
    salvage_count: int | None,
    scratch_count: int | None = None,
    scratch_only: bool = False,
    stale_preview_count: int | None = None,
    stale_preview_private_bytes: int | None = None,
) -> str:
    python = root / ".venv/bin/python"
    commands: list[str] = [
        "# 所有數字都是預覽估算。執行期間不要合併 PR；需要確認時，y 要在同一分頁輸入。"
    ]
    stale_reason = list_unavailable_reason("stale_previews", source_statuses, source_failures)
    if stale_reason is not None:
        commands.append(
            "1. 已死匯入預覽來源失敗；數量未知（不是 0），原因："
            + stale_reason
            + "；本次清單停用。"
        )
    elif stale_preview_count is None:
        commands.append("1. 已死匯入預覽數量未知（不是 0）；本次清單停用。")
    elif stale_preview_count:
        preview_command = shlex.join(
            [str(python), str(root / "tools/msa_merge.py"), "--clean-stale-previews"]
        )
        execute_command = shlex.join(
            [str(python), str(root / "tools/msa_merge.py"), "--clean-stale-previews", "--execute"]
        )
        size = (
            f"{stale_preview_private_bytes} B 獨占"
            if stale_preview_private_bytes is not None
            else "獨占大小未知"
        )
        commands.append(
            f"1. 已死匯入預覽 {stale_preview_count} 個（{size}）；先用 {preview_command} "
            f"重新預覽，再由 Owner 確認後執行 {execute_command}。"
            f"檔案與大小：{shlex.quote(str(output_dir / 'stale-preview-details.txt'))}；"
            f"路徑清單：{shlex.quote(str(output_dir / 'stale-preview-delete.txt'))}。"
        )
    else:
        commands.append("1. 已死匯入預覽為 0；無需執行 msa_merge 清理。")
    if main.get("matches_remote_main") is False:
        commands.append(
            "2. 主 checkout 落後遠端 main 時："
            f"cd {shlex.quote(str(root))} && "
            f"{shlex.join([str(python), str(root / 'tools/msa_update_main.py')])}"
        )
    elif main.get("matches_remote_main") is True:
        commands.append("2. 主 checkout 與遠端 main 一致；無需執行 msa_update_main。")
    else:
        commands.append("2. main 比對失敗；不要把狀態當成已同步，請先重新產生計畫。")
    if scratch_only:
        unavailable = list_unavailable_reason("scratch", source_statuses, source_failures)
        if unavailable is not None:
            commands.append(
                "3. _scratch 清單停用；數量未知（不是 0），原因：" + unavailable + "。"
            )
        elif scratch_count is None:
            commands.append("3. _scratch 數量未知（不是 0）；本次清單停用。")
        elif scratch_count:
            commands.append(
                "3. _scratch 舊任務輸出：執行前會重新預覽；被 msa_delete 擋下的項目會自動略過："
                + shlex.join(
                    [
                        str(python),
                        str(root / "tools/msa_delete.py"),
                        "--execute",
                        "--from-list",
                        str(output_dir / "scratch-delete.txt"),
                    ]
                )
            )
        else:
            commands.append("3. SCRATCH_DELETE_NOW 為 0；無需執行 msa_delete。")
        return "\n".join(commands) + "\n"

    unavailable = list_unavailable_reason("backups", source_statuses, source_failures)
    if unavailable is not None:
        commands.append("3. 備份清單停用；數量未知（不是 0），原因：" + unavailable + "。")
    elif backup_count is None:
        commands.append("3. 備份清單停用；數量未知（不是 0）。")
    elif backup_count:
        commands.append(
            f"3. 舊備份（{backup_count} 項，預覽估算）："
            f"{shlex.join([str(python), str(root / 'tools/msa_backup_retention.py'), '--execute'])}"
        )
    else:
        commands.append("3. 舊備份 DELETE 為 0；無需執行 msa_backup_retention。")

    unavailable = list_unavailable_reason("clones", source_statuses, source_failures)
    if unavailable is not None:
        commands.append("4. 複本清單停用；數量未知（不是 0），原因：" + unavailable + "。")
    elif clone_count is None:
        commands.append("4. 複本清單停用；數量未知（不是 0）。")
    elif clone_count:
        commands.append(
            f"4. 已釋放複本（{clone_count} 項）："
            + shlex.join(
                [
                    str(python),
                    str(root / "tools/msa_delete.py"),
                    "--execute",
                    "--from-list",
                    str(output_dir / "clones.txt"),
                ]
            )
        )
    else:
        commands.append("4. CLONE_DELETE_NOW 為 0；無需執行 msa_delete。")

    unavailable = list_unavailable_reason("worktrees", source_statuses, source_failures)
    if unavailable is not None:
        commands.append("5. worktree 刪除清單停用；數量未知（不是 0），原因：" + unavailable + "。")
    elif delete_count is None:
        commands.append("5. worktree 刪除清單停用；數量未知（不是 0）。")
    elif delete_count:
        commands.append(
            f"5. 乾淨 worktree（{delete_count} 項）："
            + shlex.join(
                [
                    str(python),
                    str(root / "tools/msa_delete.py"),
                    "--execute",
                    "--from-list",
                    str(output_dir / "worktrees-delete.txt"),
                ]
            )
        )
    else:
        commands.append("5. DELETE_NOW worktree 為 0；無需執行 msa_delete。")

    unavailable = list_unavailable_reason("scratch", source_statuses, source_failures)
    if unavailable is not None:
        commands.append("6. _scratch 清單停用；數量未知（不是 0），原因：" + unavailable + "。")
    elif scratch_count is None:
        commands.append("6. _scratch 清單停用；數量未知（不是 0）。")
    elif scratch_count:
        commands.append(
            "6. _scratch 舊任務輸出（執行前會重新預覽，被擋項目自動略過）："
            + shlex.join(
                [
                    str(python),
                    str(root / "tools/msa_delete.py"),
                    "--execute",
                    "--from-list",
                    str(output_dir / "scratch-delete.txt"),
                ]
            )
        )
    else:
        commands.append("6. SCRATCH_DELETE_NOW 為 0；無需執行 _scratch msa_delete。")

    unavailable = list_unavailable_reason("salvage", source_statuses, source_failures)
    if unavailable is not None:
        commands.append("7–8. salvage 清單停用；數量未知（不是 0），原因：" + unavailable + "。")
    elif salvage_count is None:
        commands.append("7–8. salvage 清單停用；數量未知（不是 0）。")
    elif salvage_count:
        commands.append(
            "7. 準備 salvage："
            + shlex.join([str(python), str(root / "tools/msa_worktree_salvage.py"), "prepare"])
        )
        commands.append(
            "8. 使用 prepare 印出的 manifest 執行："
            + shlex.join(
                [
                    str(python),
                    str(root / "tools/msa_worktree_salvage.py"),
                    "--execute",
                    "--salvage",
                    "<prepare 印出的 manifest 絕對路徑>",
                ]
            )
        )
    else:
        commands.append("7–8. SALVAGE_NOW 為 0；無需準備或執行 salvage。")
    commands.append(
        "9. 確認上述步驟完成後清空垃圾桶，再檢查空間："
        + shlex.join(["osascript", "-e", 'tell application "Finder" to empty trash'])
        + f" && df -h {shlex.quote(str(root))}"
    )
    return "\n".join(commands) + "\n"


def build_plan(
    output_dir: Path,
    *,
    runtime: msa_delete.Runtime,
    now_epoch: float | None = None,
    scratch_only: bool = False,
    previous_plan: JsonObject | None = None,
    runner: Runner = _run,
    delete_preview: DecisionFor | None = None,
    protection_snapshot: msa_delete.ProtectionSnapshot | None = None,
    salvage_preview: Callable[[msa_delete.Runtime], JsonObject] | None = None,
    private_size: PrivateSizeFor = _private_size,
) -> tuple[JsonObject, int]:
    """Collect sources and assemble JSON-safe output; caller owns output writes."""
    with ThreadPoolExecutor(max_workers=5, thread_name_prefix="msa-source") as probes:
        return _build_plan(
            output_dir, probes=probes, runtime=runtime, now_epoch=now_epoch,
            scratch_only=scratch_only, previous_plan=previous_plan, runner=runner,
            delete_preview=delete_preview, protection_snapshot=protection_snapshot,
            salvage_preview=salvage_preview, private_size=private_size,
        )


def _build_plan(
    output_dir: Path,
    *,
    probes: ThreadPoolExecutor,
    runtime: msa_delete.Runtime,
    now_epoch: float | None = None,
    scratch_only: bool = False,
    previous_plan: JsonObject | None = None,
    runner: Runner = _run,
    delete_preview: DecisionFor | None = None,
    protection_snapshot: msa_delete.ProtectionSnapshot | None = None,
    salvage_preview: Callable[[msa_delete.Runtime], JsonObject] | None = None,
    private_size: PrivateSizeFor = _private_size,
) -> tuple[JsonObject, int]:
    """Collect sources and assemble JSON-safe output; caller owns output writes."""
    root = (runtime.main_checkout or runtime.repo).resolve()
    scratch_root = root / ".task-data" / "_scratch"
    effective_now = time.time() if now_epoch is None else now_epoch
    failures: list[dict[str, str]] = []
    timings: dict[str, float] = {}
    items: list[JsonObject] = []
    sources: dict[str, object] = {}
    record_details: dict[str, dict[str, str]] = {}
    records: list[tuple[Path, str | None]] = []
    worker_budget = {
        "scratch_inspections": adaptive_worker_count(SCRATCH_INSPECTION_WORKERS),
        "worktree_states": adaptive_worker_count(WORKTREE_DELETE_WORKERS),
        "worktree_delete_previews": adaptive_worker_count(WORKTREE_DELETE_WORKERS),
        "worktree_fingerprints": adaptive_worker_count(WORKTREE_FINGERPRINT_WORKERS),
        "salvage_previews": adaptive_worker_count(SALVAGE_PREVIEW_WORKERS),
    }

    def timed(name: str, action: Callable[[], _Result]) -> _Result:
        started = time.monotonic()
        print(f"msa_reclaim_plan: checking {name}", file=sys.stderr, flush=True)
        try:
            return action()
        finally:
            timings[name] = round(time.monotonic() - started, 3)
            print(f"msa_reclaim_plan: {name} {timings[name]}s", file=sys.stderr, flush=True)

    # The guard's output has not yet passed the merge-pending and count checks.
    clones_list = output_dir / ".holders-unfiltered.pending"

    def retention_call() -> JsonObject:
        result = _require_success(
            runner,
            [
                str(root / ".venv/bin/python"),
                str(root / "tools/msa_backup_retention.py"),
                "--json",
            ],
            cwd=root,
            source="msa_backup_retention --json",
            timeout=300,
        )
        return _object(
            _parse_json(result.stdout, "msa_backup_retention --json"), "retention"
        )

    def holders_call() -> JsonObject:
        result = _require_success(
            runner,
            [
                str(root / ".venv/bin/python"),
                str(root / "tools/msa_scratch_clone_guard.py"),
                "holders",
                "--delete-list",
                str(clones_list),
            ],
            cwd=root,
            source="msa_scratch_clone_guard holders",
            timeout=600,
        )
        return _holders_report(result.stdout)

    # Collect independent snapshots concurrently. Only the final scratch
    # classification depends on holder data. Never publish a partial probe.
    main_job = probes.submit(timed, "main", lambda: _main_comparison(runner, root))
    retention_job = None if scratch_only else probes.submit(timed, "retention", retention_call)
    holders_job = probes.submit(timed, "holders", holders_call)

    def holder_input() -> JsonObject:
        try:
            return holders_job.result()
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
            # The final source gate disables both lists on this error.
            return {}

    if not scratch_only:
        try:
            records, record_details = timed(
                "worktree_list", lambda: _worktree_snapshot(runner, root)
            )
            sources["worktrees"] = {"status": "ok", "listed_count": len(records)}
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            failures.append({"source": "worktree_list", "error": str(exc)})
            sources["worktrees"] = {"status": "failed", "listed_count": 0, "reason": str(exc)}

    # Bind a single recent-use observation to this inventory only. If a
    # directory cannot be enumerated, both the error and its scope survive.
    scratch_paths_job = probes.submit(_scratch_top_dirs, scratch_root)

    def recent_snapshot() -> msa_delete.DeleteManager:
        recent = msa_delete.DeleteManager(runtime)
        targets = {str(path.expanduser().absolute()) for path, _ in records}
        # inspect_scratch surfaces the original failure to the source gate.
        with suppress(OSError, RuntimeError, ValueError):
            targets.update(str(path.expanduser().absolute()) for path in scratch_paths_job.result())
        try:
            recent.prepare_recent_conversation_paths(
                targets, now_ns=int(effective_now * 1_000_000_000)
            )
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            recent.recent_conversation_error = str(exc)
        return recent

    recent_job = probes.submit(timed, "recent_paths", recent_snapshot)

    def inspect_scratch() -> tuple[list[JsonObject], list[dict[str, str]]]:
        scratch_paths = scratch_paths_job.result()
        return timed(
            "scratch_inventory",
            lambda: classify_scratch(
                scratch_root,
                output_dir=output_dir,
                root=root,
                runner=runner,
                holders_report=holder_input,
                now_epoch=effective_now,
                worker_count=worker_budget["scratch_inspections"],
                paths=scratch_paths,
                recent_lookup=recent_job.result,
                timings=timings,
            ),
        )

    scratch_job = probes.submit(timed, "scratch_total", inspect_scratch)
    state_fingerprints: dict[str, str | None] = {}
    worktree_reuse_context: str | None = None
    reused_items: dict[str, JsonObject] = {}
    if not scratch_only:
        delete_manager = msa_delete.DeleteManager(runtime)
        delete_manager._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]
        protected: msa_delete.ProtectionSnapshot = (
            protection_snapshot
            if protection_snapshot is not None
            else msa_delete.ProtectionSnapshot()
        )
        if protection_snapshot is None:
            try:
                protected = timed(
                    "protection_snapshot", delete_manager._collect_protections  # pyright: ignore[reportPrivateUsage]
                )
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                failures.append({"source": "protection_snapshot", "error": str(exc)})
                protected.errors.append(str(exc))
        protection_failed = bool(protected.errors or protected.gh_error)
        sources["protection_snapshot"] = {
            "status": "failed" if protection_failed else "ok",
            "reason": "; ".join([*protected.errors, protected.gh_error or ""])
            if protection_failed
            else None,
        }
        if protection_failed:
            protection_text = "; ".join([*protected.errors, protected.gh_error or ""])
            if not any(failure.get("source") == "worktree_protection" for failure in failures):
                failures.append({"source": "worktree_protection", "error": protection_text})

        extras_by_path: dict[str, dict[str, object]] = {}
        if records and not protection_failed:
            try:
                worktree_reuse_context, extras_by_path = timed(
                    "worktree_reuse_context",
                    lambda: _worktree_reuse_context(
                        runtime, records, protected, runner=runner, now_epoch=effective_now,
                        recent=recent_job.result(),
                    ),
                )
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError):
                worktree_reuse_context = None
                extras_by_path = {}

        fingerprint_start = time.monotonic()
        print("msa_reclaim_plan: checking worktree fingerprints", file=sys.stderr, flush=True)
        state_fingerprints = _worktree_state_fingerprints(
            records,
            main_checkout=root,
            record_details=record_details,
            extras_by_path=extras_by_path,
            protected=protected,
            reuse_context_available=worktree_reuse_context is not None,
            worker_count=worker_budget["worktree_fingerprints"],
        )

        timings["worktree_fingerprints"] = round(time.monotonic() - fingerprint_start, 3)
        prior_context, prior_items = _previous_worktree_items(previous_plan)
        if (
            worktree_reuse_context is not None
            and prior_context == worktree_reuse_context
            and not protection_failed
            and _object(sources.get("worktrees", {}), "worktrees source").get("status") == "ok"
        ):
            for path, _lock_reason in records:
                key = os.path.normpath(str(path))
                reusable = _reusable_worktree_item(
                    prior_items.get(key),
                    state_fingerprints.get(key),
                    previous_context=prior_context,
                    current_context=worktree_reuse_context,
                )
                if reusable is not None:
                    reused_items[key] = reusable

        records_to_check = [
            record for record in records if os.path.normpath(str(record[0])) not in reused_items
        ]
        context: _WorktreeContext | None = None
        if delete_preview is None and records_to_check and not protection_failed:
            try:
                context = timed(
                    "worktree_context",
                    lambda: _build_worktree_context(
                        runtime,
                        records_to_check,
                        protected,
                        worker_count=worker_budget["worktree_states"],
                        recent=recent_job.result(),
                    ),
                )
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                failures.append({"source": "worktree_context", "error": str(exc)})
                protected.errors.append(f"worktree context failed: {exc}")
                protection_failed = True
                sources["worktree_context"] = {"status": "failed", "reason": str(exc)}
                reused_items.clear()
                records_to_check = records
                context = None
            else:
                protected = context.protections
                context_issue = "; ".join(
                    [*protected.errors, protected.gh_error or ""]
                ).strip("; ")
                if _is_gh_timeout(protected.gh_error):
                    reused_items.clear()
                    records_to_check = records
                    try:
                        context = timed(
                            "worktree_context_retry",
                            lambda: _build_worktree_context(
                                runtime,
                                records,
                                protected,
                                worker_count=worker_budget["worktree_states"],
                            ),
                        )
                    except (
                        OSError,
                        RuntimeError,
                        ValueError,
                        subprocess.SubprocessError,
                    ) as exc:
                        context_issue = f"worktree context retry failed: {exc}"
                    else:
                        protected = context.protections
                        context_issue = "; ".join(
                            [*protected.errors, protected.gh_error or ""]
                        ).strip("; ")
                if protected.errors or protected.gh_error:
                    context_issue = context_issue or "worktree protection could not be verified"
                    failures.append({"source": "worktree_context", "error": context_issue})
                    sources["worktree_context"] = {
                        "status": "failed",
                        "reason": context_issue,
                    }
                    protection_failed = True
                    reused_items.clear()
                    records_to_check = records
                    context = None
                else:
                    sources["worktree_context"] = {
                        "status": "ok",
                        "checked_count": len(records_to_check),
                        "reused_count": len(reused_items),
                    }
        elif protection_failed:
            sources["worktree_context"] = {
                "status": "not_run",
                "reason": "protection source failed",
            }
        else:
            sources["worktree_context"] = {
                "status": "ok",
                "checked_count": len(records_to_check),
                "reused_count": len(reused_items),
            }

        def assess(path: Path) -> msa_delete.Decision:
            if protected.errors or protected.gh_error:
                return msa_delete.Decision(
                    False, str(path), path, "none", None, "protection source error"
                )
            return delete_manager.evaluate(str(path))

        preview_for_target = (
            _independent_worktree_delete_preview(runtime, context)
            if delete_preview is None and context is not None
            else delete_preview or assess
        )
        decision_cache: dict[str, msa_delete.Decision | Exception] = {}
        salvage_targets: list[Path] = []
        if records_to_check:
            decision_cache, salvage_targets = timed(
                "worktree_precheck",
                lambda: _worktree_delete_results(
                    records_to_check,
                    runtime=runtime,
                    protected=protected,
                    delete_preview=preview_for_target,
                    worker_count=(
                        worker_budget["worktree_delete_previews"]
                        if delete_preview is None
                        else 1
                    ),
                ),
            )

        def cached_preview(path: Path) -> msa_delete.Decision:
            cached = decision_cache.get(os.path.normpath(str(path)))
            if isinstance(cached, msa_delete.Decision):
                return cached
            if isinstance(cached, Exception):
                raise cached
            return preview_for_target(path)

        salvage_data: JsonObject = {"candidates": [], "kept": {}}
        salvage_errors: dict[str, str] = {}
        salvage_complete = not protection_failed
        if protection_failed:
            sources["salvage"] = {"status": "not_run", "reason": "protection source failed"}
        elif not records:
            sources["salvage"] = {"status": "ok", "checked_count": 0, "error_count": 0}
        elif records_to_check:
            try:
                if salvage_preview is None:
                    if not salvage_targets:
                        salvage_data = {"candidates": [], "kept": {}}
                    elif context is None:
                        salvage_data = _object(
                            timed("salvage_preview", lambda: msa_worktree_salvage.preview(runtime)),
                            "salvage preview",
                        )
                    else:
                        salvage_data, salvage_errors = timed(
                            "salvage_preview",
                            lambda: _salvage_preview_parallel(
                                runtime,
                                salvage_targets,
                                context=context,
                                worker_count=worker_budget["salvage_previews"],
                            ),
                        )
                else:
                    salvage_data = _object(
                        timed("salvage_preview", lambda: salvage_preview(runtime)),
                        "salvage preview",
                    )
                salvage_complete = True
                sources["salvage"] = {
                    "status": "partial" if salvage_errors else "ok",
                    "checked_count": len(salvage_targets),
                    "error_count": len(salvage_errors),
                    "reused_count": sum(
                        item.get("category") == "SALVAGE_NOW" for item in reused_items.values()
                    ),
                }
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
                failures.append({"source": "salvage_preview", "error": str(exc)})
                sources["salvage"] = {"status": "failed", "reason": str(exc)}
                salvage_complete = False
        else:
            sources["salvage"] = {
                "status": "ok",
                "checked_count": 0,
                "error_count": 0,
                "reused_count": sum(
                    item.get("category") == "SALVAGE_NOW" for item in reused_items.values()
                ),
            }

        new_worktree_items = timed(
            "worktree_assessment",
            lambda: classify_worktrees(
                records_to_check,
                main_checkout=root,
                protected=protected,
                delete_preview=cached_preview,
                salvage_preview=salvage_data,
                salvage_complete=salvage_complete,
                salvage_errors=salvage_errors,
                private_size=private_size,
                state_fingerprints=state_fingerprints,
                worktree_heads={
                    key: details.get("HEAD") for key, details in record_details.items()
                },
            ),
        )
        new_by_path = {
            os.path.normpath(str(item["path"])): item for item in new_worktree_items
        }
        worktree_items = [
            reused_items.get(os.path.normpath(str(path)))
            or new_by_path[os.path.normpath(str(path))]
            for path, _lock_reason in records
        ]
        worktree_list_complete = (
            _object(sources.get("worktrees", {}), "worktrees source").get("status") == "ok"
        )
        calculated_worktree_counts = count_categories(worktree_items, WORKTREE_CATEGORIES)
        worktree_counts: dict[str, int | None] = dict(calculated_worktree_counts)
        if not worktree_list_complete:
            worktree_counts = {category: None for category in WORKTREE_CATEGORIES}
        elif sum(calculated_worktree_counts.values()) != len(records):
            failures.append(
                {
                    "source": "worktree_classification",
                    "error": "category counts do not equal the porcelain worktree count",
                }
            )
        if protection_failed:
            worktree_counts["DELETE_NOW"] = None
            worktree_counts["SALVAGE_NOW"] = None
    else:
        worktree_items = []
        worktree_list_complete = False
        worktree_counts = {category: None for category in WORKTREE_CATEGORIES}
        sources["worktrees"] = {"status": "not_run", "reason": "--scratch-only"}
        sources["protection_snapshot"] = {"status": "not_run", "reason": "--scratch-only"}
        sources["worktree_context"] = {"status": "not_run", "reason": "--scratch-only"}
        sources["salvage"] = {"status": "not_run", "reason": "--scratch-only"}

    try:
        sources["main"] = main_job.result()
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        failures.append({"source": "main", "error": str(exc)})
        sources["main"] = {"matches_remote_main": None}

    retention_report: JsonObject = {}
    if scratch_only:
        sources["retention"] = {"status": "not_run", "reason": "--scratch-only"}
    else:
        try:
            assert retention_job is not None
            retention_report = retention_job.result()
            backup_items = _retention_items(retention_report)
            items.extend(backup_items)
            sources["retention"] = {"status": "ok", "delete_count": len(backup_items)}
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            failures.append({"source": "retention", "error": str(exc)})
            sources["retention"] = {"status": "failed", "reason": str(exc)}

    holders_report: JsonObject = {}
    try:
        holders_report = holders_job.result()
        if clones_list.is_symlink() or not clones_list.is_file():
            raise RuntimeError("holders did not create a regular clone delete list")
        items.extend(
            _clone_delete_items(
                holders_report,
                private_size,
                scratch_root=scratch_root,
                audit_path=scratch_root / "merge_pending_audit" / "merged_verified.json",
                runtime=runtime,
            )
        )
        items.extend(_unknown_clones(holders_report, root / ".task-data/_scratch"))
        raw_delete_list: object = holders_report.get("delete_list", [])
        delete_assets = (
            cast(list[object], raw_delete_list) if isinstance(raw_delete_list, list) else []
        )
        sources["holders"] = {
            "status": "ok",
            "delete_asset_count": len(delete_assets),
            "unknown_count": sum(1 for item in items if item["category"] == "CLONE_UNKNOWN"),
        }
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        failures.append({"source": "holders", "error": str(exc)})
        sources["holders"] = {"status": "failed", "reason": str(exc)}
        holders_report = {}

    stale_preview_items: list[JsonObject] = []
    if scratch_only:
        sources["stale_previews"] = {"status": "not_run", "reason": "--scratch-only"}
    else:
        try:
            stale_preview_items = timed(
                "stale_previews", lambda: _stale_preview_items(root, private_size)
            )
            items.extend(stale_preview_items)
            known_private_sizes = [
                item.get("private_bytes") for item in stale_preview_items
            ]
            sources["stale_previews"] = {
                "status": "ok",
                "listed_count": len(stale_preview_items),
                "private_bytes": (
                    sum(cast(int, value) for value in known_private_sizes)
                    if all(isinstance(value, int) for value in known_private_sizes)
                    else None
                ),
            }
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            failures.append({"source": "stale_previews", "error": str(exc)})
            sources["stale_previews"] = {"status": "failed", "reason": str(exc)}

    scratch_items: list[JsonObject] = []
    scratch_failures: list[dict[str, str]] = []
    try:
        scratch_items, scratch_failures = scratch_job.result()
        holders_complete = (
            _object(sources.get("holders", {}), "holders source").get("status") == "ok"
        )
        if scratch_failures or not holders_complete:
            unavailable_reasons = [
                str(failure.get("error", "scratch source failed")) for failure in scratch_failures
            ]
            if not holders_complete:
                unavailable_reasons.append(
                    str(_object(sources.get("holders", {}), "holders source").get("reason")
                        or "holders source failed")
                )
            for item in scratch_items:
                if item.get("category") == "SCRATCH_DELETE_NOW":
                    item["category"] = "SCRATCH_UNKNOWN"
                    item["reason"] = (
                        "; ".join(unavailable_reasons)
                        + "; this path is not in a deletion list"
                    )
        items.extend(scratch_items)
        failures.extend(scratch_failures)
        sources["scratch"] = {
            "status": "failed" if scratch_failures else "ok",
            "listed_count": len(scratch_items),
            "failure_count": len(scratch_failures),
            "reason": "; ".join(
                f"{failure.get('source', 'scratch')}: {failure.get('error', 'unknown error')}"
                for failure in scratch_failures
            )
            if scratch_failures
            else None,
        }
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        failures.append({"source": "scratch_inventory", "error": str(exc)})
        sources["scratch"] = {"status": "failed", "listed_count": 0, "reason": str(exc)}

    items.extend(worktree_items)
    scratch_counts: dict[str, int | None] = dict(
        count_categories(scratch_items, SCRATCH_CATEGORIES)
    )
    scratch_source_complete = (
        not scratch_failures
        and _object(sources.get("scratch", {}), "scratch source").get("status") == "ok"
        and list_unavailable_reason("scratch", sources, failures) is None
    )
    scratch_delete_count: int | None = (
        scratch_counts["SCRATCH_DELETE_NOW"] if scratch_source_complete else None
    )
    if not scratch_source_complete:
        scratch_counts["SCRATCH_DELETE_NOW"] = None
    scratch_sizes: dict[str, int | None] = {}
    for category in SCRATCH_CATEGORIES:
        category_items = [item for item in scratch_items if item.get("category") == category]
        category_sizes = [item.get("logical_bytes") for item in category_items]
        scratch_sizes[category] = (
            None
            if any(not isinstance(value, int) for value in category_sizes)
            else sum(cast(int, value) for value in category_sizes)
        )
    if not scratch_source_complete:
        scratch_sizes["SCRATCH_DELETE_NOW"] = None

    worktree_heads = {key: details.get("HEAD") for key, details in record_details.items()}
    _annotate_item_identity(items, worktree_heads=worktree_heads)
    counts: dict[str, int | None] = dict(count_categories(items, ALL_CATEGORIES))
    owner_list_status: dict[str, JsonObject] = {}
    for list_name, categories in LIST_CATEGORIES.items():
        unavailable = list_unavailable_reason(list_name, sources, failures)
        owner_list_status[list_name] = {
            "status": "disabled" if unavailable is not None else "available",
            "reason": unavailable,
        }
        if unavailable is not None:
            for category in categories:
                counts[category] = None
                if category in worktree_counts:
                    worktree_counts[category] = None
    main_data = _object(sources.get("main", {}), "main comparison")
    code = 2 if failures else 0
    plan: JsonObject = {
        "format_version": 2,
        "status": "PARTIAL" if failures else "COMPLETE",
        "exit_code": code,
        "project_root": str(root),
        "observed_at": datetime.fromtimestamp(effective_now, UTC).isoformat(timespec="seconds"),
        "origin_main": main_data.get("remote_main"),
        "main_checkout": main_data,
        "sources": sources,
        "failures": failures,
        "counts": counts,
        "worktree_total": len(records) if worktree_list_complete else None,
        "worktree_counts": worktree_counts,
        "scratch_total": len(scratch_items) if scratch_source_complete else None,
        "scratch_counts": scratch_counts,
        "scratch_logical_bytes_by_category": scratch_sizes,
        "scratch_delete_count": scratch_delete_count,
        "scratch_only": scratch_only,
        "owner_list_status": owner_list_status,
        "worktree_reuse_context": worktree_reuse_context,
        "worker_budget": worker_budget,
        "items": items,
        "timings_seconds": timings,
        "estimates_are_preview_only": True,
    }
    safe_plan = _object(_parse_json(json.dumps(plan, ensure_ascii=False), "plan"), "plan")
    return safe_plan, code


def validate_output_dir(output_dir: Path, scratch_root: Path) -> Path:
    if not output_dir.is_absolute() or ".." in output_dir.parts:
        raise ValueError("--output-dir must be an absolute path without parent traversal")
    if output_dir == scratch_root or not output_dir.is_relative_to(scratch_root):
        raise ValueError("--output-dir must be a new directory below .task-data/_scratch")
    if not output_dir.parent.is_dir():
        raise ValueError("--output-dir parent must already exist")
    current = Path(output_dir.anchor)
    for component in output_dir.parts[1:]:
        current /= component
        if current.exists() or current.is_symlink():
            current.lstat()
            if os.path.islink(current):
                raise ValueError(f"--output-dir path contains a symlink: {current}")
            if current == output_dir:
                raise ValueError("--output-dir already exists")
            if not current.is_dir():
                raise ValueError(f"--output-dir parent is not a directory: {current}")
    return output_dir


def write_outputs(output_dir: Path, plan: JsonObject) -> None:
    sources = _object(plan["sources"], "sources")
    owner_list_status = _object(plan.get("owner_list_status", {}), "owner list status")
    counts = cast(dict[str, int | None], plan["counts"])

    def list_available(name: str) -> bool:
        status = _object(owner_list_status.get(name, {}), f"{name} list status")
        return status.get("status") == "available"

    clones_path = output_dir / "clones.txt"
    clone_categories: dict[str, set[str]] = {}
    for item in _object_list(plan["items"]):
        category = item.get("category")
        path = item.get("path")
        if category in {"CLONE_DELETE_NOW", "CLONE_UNKNOWN"} and isinstance(path, str):
            key = os.path.normcase(os.path.normpath(path))
            clone_categories.setdefault(key, set()).add(cast(str, category))
    clone_conflict = any(
        "CLONE_DELETE_NOW" in categories and categories != {"CLONE_DELETE_NOW"}
        for categories in clone_categories.values()
    )
    clone_paths = sorted(
        {
            str(item["path"])
            for item in _object_list(plan["items"])
            if item.get("category") == "CLONE_DELETE_NOW"
            and isinstance(item.get("path"), str)
        }
    )
    clone_count = counts.get("CLONE_DELETE_NOW")
    if not list_available("clones"):
        counts["CLONE_DELETE_NOW"] = None
        clone_paths = []
    elif clone_conflict:
        owner_list_status["clones"] = {
            "status": "disabled",
            "reason": "conflicting final clone classifications share a path",
        }
        counts["CLONE_DELETE_NOW"] = None
        clone_paths = []
    elif type(clone_count) is not int or clone_count < 0 or clone_count != len(clone_paths):
        owner_list_status["clones"] = {
            "status": "disabled",
            "reason": "final clone classification count does not match actionable paths",
        }
        counts["CLONE_DELETE_NOW"] = None
        clone_paths = []
    # A retry or an interrupted export must not expose a stale or partial list.
    if clones_path.is_symlink():
        raise ValueError("refusing symlink at clones.txt")
    clones_path.write_text("", encoding="utf-8")
    stale_preview_paths = [
        str(item["path"])
        for item in _object_list(plan["items"])
        if item.get("category") == "STALE_PREVIEW_DELETE_NOW"
    ] if list_available("stale_previews") else []
    (output_dir / "stale-preview-delete.txt").write_text(
        "".join(f"{path}\n" for path in stale_preview_paths), encoding="utf-8"
    )
    stale_details = [
        item
        for item in _object_list(plan["items"])
        if item.get("category") == "STALE_PREVIEW_DELETE_NOW"
    ] if list_available("stale_previews") else []
    detail_lines: list[str] = []
    for item in stale_details:
        private_bytes = item.get("private_bytes")
        logical_bytes = item.get("logical_bytes")
        private_text = f"{private_bytes} B" if isinstance(private_bytes, int) else "未知"
        logical_text = f"{logical_bytes} B" if isinstance(logical_bytes, int) else "未知"
        detail_lines.append(
            f"{item['path']}\t獨占={private_text}\t檔案大小={logical_text}\t{item['reason']}\n"
        )
    (output_dir / "stale-preview-details.txt").write_text(
        "".join(detail_lines), encoding="utf-8"
    )
    delete_paths = [
        str(item["path"])
        for item in _object_list(plan["items"])
        if item.get("category") == "DELETE_NOW"
    ] if list_available("worktrees") else []
    (output_dir / "worktrees-delete.txt").write_text(
        "".join(f"{path}\n" for path in delete_paths), encoding="utf-8"
    )
    scratch_delete_paths = [
        str(item["path"])
        for item in _object_list(plan["items"])
        if item.get("category") == "SCRATCH_DELETE_NOW"
    ] if list_available("scratch") else []
    (output_dir / "scratch-delete.txt").write_text(
        "".join(f"{path}\n" for path in scratch_delete_paths), encoding="utf-8"
    )
    (output_dir / "plan.json").write_text(
        json.dumps(plan, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    stale_source = _object(sources.get("stale_previews", {}), "stale preview source")
    stale_bytes = stale_source.get("private_bytes")
    commands = owner_commands(
        root=Path(cast(str, plan["project_root"])),
        output_dir=output_dir,
        main=_object(plan["main_checkout"], "main checkout"),
        source_statuses=_object(plan["sources"], "source status"),
        source_failures=_object_list(plan["failures"]),
        backup_count=counts["BACKUP_DELETE_NOW"],
        clone_count=counts["CLONE_DELETE_NOW"],
        delete_count=counts["DELETE_NOW"],
        salvage_count=counts["SALVAGE_NOW"],
        scratch_count=cast(int | None, plan.get("scratch_delete_count")),
        scratch_only=plan.get("scratch_only") is True,
        stale_preview_count=counts["STALE_PREVIEW_DELETE_NOW"],
        stale_preview_private_bytes=stale_bytes if isinstance(stale_bytes, int) else None,
    )
    (output_dir / "owner_commands.md").write_text(
        "# Owner 指令（預覽估算）\n\n" + commands, encoding="utf-8"
    )
    if clone_paths:
        pending_list = output_dir / ".clones-final.pending"
        with pending_list.open("x", encoding="utf-8") as stream:
            stream.writelines(f"{path}\n" for path in clone_paths)
        pending_list.replace(clones_path)


def load_previous_plan(path: Path, scratch_root: Path) -> JsonObject:
    if not path.is_absolute() or not path.is_relative_to(scratch_root):
        raise ValueError("--reuse-plan must name a file below .task-data/_scratch")
    if path.is_symlink() or not path.is_file():
        raise ValueError("--reuse-plan must name an existing regular file")
    return _object(_parse_json(path.read_text(encoding="utf-8"), "reuse plan"), "reuse plan")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--output-dir", type=Path, required=True)
    parser.add_argument("--scratch-only", action="store_true")
    parser.add_argument("--reuse-plan", type=Path)
    args = parser.parse_args(argv)
    runtime = msa_delete.default_runtime()
    scratch_root = (runtime.main_checkout or runtime.repo) / ".task-data" / "_scratch"
    try:
        output_dir = validate_output_dir(args.output_dir, scratch_root)
        previous_plan = (
            load_previous_plan(args.reuse_plan, scratch_root) if args.reuse_plan else None
        )
        output_dir.mkdir(exist_ok=False)
        started = time.monotonic()
        print(
            "msa_reclaim_plan: checking main and _scratch"
            if args.scratch_only
            else "msa_reclaim_plan: checking main, backups, holders, _scratch and worktrees",
            file=sys.stderr,
            flush=True,
        )
        plan, code = build_plan(
            output_dir,
            runtime=runtime,
            scratch_only=args.scratch_only,
            previous_plan=previous_plan,
        )
        write_outputs(output_dir, plan)
        elapsed = time.monotonic() - started
        print(
            f"msa_reclaim_plan: complete in {elapsed:.1f}s; "
            f"worktrees={plan['worktree_total']} scratch={plan['scratch_total']} "
            f"failures={len(_object_list(plan['failures']))}",
            file=sys.stderr,
            flush=True,
        )
        return code
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        print(f"msa_reclaim_plan: ERROR: {exc}", file=sys.stderr, flush=True)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
