"""Read-only, fail-closed classification of registered Git worktrees."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import plistlib
import re
import stat
import subprocess
from collections import Counter, defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

HOLD_REASON_ORDER: tuple[str, ...] = (
    "PRIMARY_WORKTREE",
    "WORKTREE_MISSING",
    "FILESYSTEM_UNVERIFIED",
    "STATUS_UNVERIFIED",
    "DIRTY",
    "LOCKED",
    "REMOTE_UNVERIFIED",
    "ORIGIN_MAIN_DIVERGED",
    "UNPUSHED_COMMITS",
    "SCHEDULE_UNVERIFIED",
    "LAUNCHD_PROTECTED",
    "SCHEDULE_PROTECTED",
    "LSOF_UNVERIFIED",
    "ACTIVE_PROCESS",
    "RECENT_MODIFICATION",
    "PRESERVE_RECEIPT",
    "ACTIVE_WORKSPACE_METADATA",
    "WORKSPACE_METADATA_UNVERIFIED",
    "CAPACITY_UNVERIFIED",
    "PROTECTED_DATA",
)
ACTIVE_MARKER_RE = re.compile(r"\b(?:IN_PROGRESS|RUNNING|ACTIVE)\b", re.IGNORECASE)
PRESERVE_MARKER_RE = re.compile(r"\bPRESERVE\b")
ACTIVE_MARKER_BYTES_RE = re.compile(rb"\b(?:IN_PROGRESS|RUNNING|ACTIVE)\b", re.IGNORECASE)
PRESERVE_MARKER_BYTES_RE = re.compile(rb"\bPRESERVE\b")
METADATA_SCAN_CHUNK_BYTES = 1024 * 1024
DATABASE_SUFFIXES = frozenset({".db", ".sqlite", ".sqlite3"})
METADATA_NAMES = frozenset(
    {
        "result.json",
        "receipt.json",
        "worktree.json",
        "worktree_state.json",
        "active_workspaces.json",
        "packet.md",
    }
)
PRUNED_DIRS = frozenset({".git", ".venv", "node_modules", "__pycache__"})


@dataclass(frozen=True)
class _RegisteredWorktree:
    registered_path: str
    realpath: str
    locked: bool


def _run(args: Sequence[str], *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(args),
        cwd=cwd,
        check=False,
        capture_output=True,
        text=True,
    )


def _invoke(
    args: Sequence[str], *, cwd: Path | None = None
) -> subprocess.CompletedProcess[str] | None:
    try:
        return _run(args, cwd=cwd)
    except OSError:
        return None


def _git(repository: Path, *args: str) -> subprocess.CompletedProcess[str] | None:
    return _invoke(
        (
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "-C",
            str(repository),
            *args,
        )
    )


def _realpath(path: Path) -> str:
    return os.path.realpath(os.fspath(path))


def _parse_worktree_list(text: str) -> list[_RegisteredWorktree]:
    entries: list[_RegisteredWorktree] = []
    for block in text.split("\n\n"):
        lines = block.splitlines()
        path_line = next((line for line in lines if line.startswith("worktree ")), None)
        if path_line is None:
            continue
        registered_path = path_line[len("worktree ") :]
        path = Path(registered_path)
        if not path.is_absolute():
            path = Path.cwd() / path
        entries.append(
            _RegisteredWorktree(
                registered_path=registered_path,
                realpath=_realpath(path),
                locked=any(line == "locked" or line.startswith("locked ") for line in lines),
            )
        )
    return sorted(entries, key=lambda item: (item.realpath, item.registered_path))


def _canonical_now(now: datetime | None) -> datetime:
    value = now or datetime.now(UTC)
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _official_database_file_ids(root: Path) -> tuple[set[tuple[int, int]], bool]:
    """Return physical file identities under the primary repository database directory."""
    identities: set[tuple[int, int]] = set()
    if not root.exists():
        return identities, True
    complete = True
    pending = [root]
    while pending:
        folder = pending.pop()
        try:
            entries = sorted(os.scandir(folder), key=lambda entry: entry.name)
        except OSError:
            complete = False
            continue
        for entry in entries:
            try:
                item_stat = entry.stat(follow_symlinks=False)
            except OSError:
                complete = False
                continue
            if entry.is_dir(follow_symlinks=False):
                pending.append(Path(entry.path))
            elif stat.S_ISREG(item_stat.st_mode):
                identities.add((item_stat.st_dev, item_stat.st_ino))
    return identities, complete


def _measure_tree(
    path: Path,
    *,
    untracked_paths: set[str],
    official_database_root: str,
    official_database_file_ids: set[tuple[int, int]],
) -> tuple[int, int | None, bool, bool]:
    """Return allocated KiB, latest mtime ns, scan completeness, and local data presence."""
    allocated_blocks = 0
    latest_mtime_ns: int | None = None
    complete = True
    has_protected_data = False
    pending = [path]
    while pending:
        folder = pending.pop()
        try:
            entries = sorted(os.scandir(folder), key=lambda entry: entry.name)
        except OSError:
            complete = False
            continue
        for entry in entries:
            if entry.name == ".git":
                # Linked worktrees point here to shared metadata; it is not freed
                # with the working tree and must not be traversed.
                continue
            if entry.name == "MERGE_PENDING.json":
                has_protected_data = True
            try:
                stat_result = entry.stat(follow_symlinks=False)
            except OSError:
                complete = False
                continue
            latest_mtime_ns = max(latest_mtime_ns or 0, stat_result.st_mtime_ns)
            relative = os.path.relpath(entry.path, path).replace(os.sep, "/")
            if "_scratch" in relative.split("/") and relative in untracked_paths:
                has_protected_data = True
            if (
                relative in untracked_paths
                and Path(relative).suffix.lower() in DATABASE_SUFFIXES
            ):
                has_protected_data = True
            if entry.is_symlink():
                resolved = _realpath(Path(entry.path))
                if official_database_root and _path_is_within(resolved, official_database_root):
                    has_protected_data = True
            elif stat.S_ISREG(stat_result.st_mode) and (
                stat_result.st_dev,
                stat_result.st_ino,
            ) in official_database_file_ids:
                has_protected_data = True
            if entry.is_dir(follow_symlinks=False):
                pending.append(Path(entry.path))
            else:
                allocated_blocks += getattr(
                    stat_result,
                    "st_blocks",
                    (stat_result.st_size + 511) // 512,
                )
    try:
        root_stat = path.stat(follow_symlinks=False)
        latest_mtime_ns = max(latest_mtime_ns or 0, root_stat.st_mtime_ns)
        allocated_blocks += getattr(root_stat, "st_blocks", (root_stat.st_size + 511) // 512)
    except OSError:
        complete = False
    allocated_kib = (allocated_blocks + 1) // 2
    return allocated_kib, latest_mtime_ns, complete, has_protected_data


def _mtime_text(value_ns: int | None) -> str | None:
    if value_ns is None:
        return None
    return datetime.fromtimestamp(value_ns / 1_000_000_000, UTC).isoformat().replace("+00:00", "Z")


def _parse_origin_heads(text: str) -> dict[str, str]:
    refs: dict[str, str] = {}
    for line in text.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2 and parts[1].startswith("refs/heads/"):
            refs[parts[1]] = parts[0]
    return refs


def _git_ancestor(repository: Path, ancestor: str, descendant: str) -> bool | None:
    result = _git(repository, "merge-base", "--is-ancestor", ancestor, descendant)
    if result is None:
        return None
    if result.returncode == 0:
        return True
    if result.returncode == 1:
        return False
    return None


def _origin_main(repository: Path) -> str | None:
    result = _git(repository, "rev-parse", "--verify", "refs/remotes/origin/main^{commit}")
    if result is None or result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _worktree_head(path: Path) -> str | None:
    result = _git(path, "rev-parse", "--verify", "HEAD^{commit}")
    if result is None or result.returncode != 0:
        return None
    return result.stdout.strip() or None


def _worktree_branch_tip(path: Path) -> tuple[str | None, bool]:
    """Return the checked-out branch tip, or verify that HEAD is detached."""
    symbolic = _git(path, "symbolic-ref", "--quiet", "HEAD")
    if symbolic is None:
        return None, False
    if symbolic.returncode == 1:
        return None, True
    if symbolic.returncode != 0:
        return None, False
    branch_ref = symbolic.stdout.strip()
    if not branch_ref.startswith("refs/heads/"):
        return None, False
    tip = _git(path, "rev-parse", "--verify", f"{branch_ref}^{{commit}}")
    if tip is None or tip.returncode != 0:
        return None, False
    value = tip.stdout.strip()
    return value or None, bool(value)


def _remote_reaches_head(repository: Path, head: str, remote_refs: dict[str, str]) -> bool | None:
    result = _git(
        repository,
        "for-each-ref",
        f"--contains={head}",
        "--format=%(refname)%09%(objectname)",
        "refs/remotes/origin",
    )
    if result is None or result.returncode != 0:
        return None
    live_local_refs: dict[str, str] = {}
    for line in result.stdout.splitlines():
        parts = line.split("\t", 1)
        if len(parts) == 2:
            live_local_refs[parts[0]] = parts[1]
    for remote_ref, remote_sha in remote_refs.items():
        local_ref = "refs/remotes/origin/" + remote_ref.removeprefix("refs/heads/")
        if live_local_refs.get(local_ref) == remote_sha:
            return True
    return False


def _parse_lsof_paths(output: str) -> list[tuple[str, str | None]]:
    fields = output.split("\0") if "\0" in output else output.splitlines()
    current_pid: str | None = None
    rows: list[tuple[str, str | None]] = []
    for field in fields:
        if not field:
            continue
        marker, value = field[0], field[1:]
        if marker == "p":
            current_pid = value
        elif marker == "n" and value:
            rows.append((value.removesuffix(" (deleted)"), current_pid))
    return rows


def _path_is_within(value: str, root: str) -> bool:
    normalized = os.path.normpath(value)
    return normalized == root or normalized.startswith(root + os.sep)


def _check_open_files(paths: Sequence[str]) -> tuple[bool, set[str]]:
    result = _invoke(("lsof", "-nP", "-F0pcfn"))
    if result is None or result.returncode != 0 or result.stderr.strip():
        return False, set()
    opened: set[str] = set()
    roots = sorted(set(paths), key=lambda value: (-len(value), value))
    for name, _pid in _parse_lsof_paths(result.stdout):
        lexical = os.path.normpath(name)
        try:
            resolved = _realpath(Path(name))
        except (OSError, ValueError):
            resolved = lexical
        for root in roots:
            if _path_is_within(lexical, root) or _path_is_within(resolved, root):
                opened.add(root)
                break
    return True, opened


def _walk_files(root: Path, *, suffixes: set[str] | None = None) -> tuple[list[Path], bool]:
    files: list[Path] = []
    complete = True
    try:
        root_stat = root.stat()
    except FileNotFoundError:
        return files, True
    except OSError:
        return files, False
    if not stat.S_ISDIR(root_stat.st_mode):
        return files, False

    def onerror(_error: OSError) -> None:
        nonlocal complete
        complete = False

    for current, directories, names in os.walk(
        root, topdown=True, followlinks=False, onerror=onerror
    ):
        directories[:] = sorted(name for name in directories if name not in PRUNED_DIRS)
        for name in sorted(names):
            candidate = Path(current) / name
            if suffixes is None or candidate.suffix.lower() in suffixes:
                files.append(candidate)
    return files, complete


def _project_schedule_files(repository: Path, extra: Sequence[Path]) -> tuple[list[Path], bool]:
    result = _git(repository, "ls-files", "--cached", "-z")
    if result is None or result.returncode != 0:
        return [], False
    tracked: set[Path] = set()
    for relative in result.stdout.split("\0"):
        if not relative:
            continue
        candidate = repository / relative
        lowered = relative.lower()
        is_schedule_file = bool(re.search(r"(?:launch|schedul|cron)", lowered))
        if candidate.is_file() and (candidate.suffix.lower() == ".plist" or is_schedule_file):
            tracked.add(candidate)

    complete = True
    config_roots = (
        repository / "launchd",
        repository / ".launchd",
        repository / "schedules",
        repository / "config" / "launchd",
        repository / "config" / "schedules",
        repository / "tools" / "launchd",
    )
    for root in config_roots:
        discovered, was_complete = _walk_files(root)
        tracked.update(discovered)
        complete = complete and was_complete
    for path in extra:
        tracked.add(path)
    return sorted(tracked), complete


def _flatten_plist(value: object) -> list[str]:
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        entries = cast(dict[object, object], value)
        strings: list[str] = []
        for key, item in entries.items():
            if isinstance(key, str):
                strings.append(key)
            strings.extend(_flatten_plist(item))
        return strings
    if isinstance(value, list):
        items = cast(list[object], value)
        return [string for item in items for string in _flatten_plist(item)]
    return []


def _scan_schedule_references(
    repository: Path,
    home: Path,
    worktrees: Sequence[_RegisteredWorktree],
    extra_project_schedule_paths: Sequence[Path],
) -> tuple[bool, dict[str, set[str]], int]:
    launch_agents = home / "Library" / "LaunchAgents"
    try:
        if not launch_agents.is_dir() or not os.access(launch_agents, os.R_OK | os.X_OK):
            return False, {}, 0
        with os.scandir(launch_agents) as entries:
            launch_files = sorted(
                Path(entry.path)
                for entry in entries
                if entry.name.endswith(".plist")
            )
        for path in launch_files:
            if not path.is_file() or not os.access(path, os.R_OK):
                return False, {}, 0
    except OSError:
        return False, {}, 0

    project_files, project_complete = _project_schedule_files(
        repository, extra_project_schedule_paths
    )
    if not project_complete:
        return False, {}, len(launch_files) + len(project_files)
    references: dict[str, set[str]] = defaultdict(set)
    all_worktrees = {item.realpath: item for item in worktrees}
    files = [(path, "plist") for path in launch_files]
    files.extend((path, "project") for path in project_files)
    for path, source in files:
        try:
            raw = path.read_bytes()
            if len(raw) > 20 * 1024 * 1024:
                return False, references, len(files)
            text = raw.decode("utf-8", errors="ignore")
            if source == "plist":
                try:
                    text += "\n" + "\n".join(_flatten_plist(plistlib.loads(raw)))
                except (plistlib.InvalidFileException, ValueError, TypeError):
                    return False, references, len(files)
        except OSError:
            return False, references, len(files)
        for registered in all_worktrees.values():
            identities = (registered.registered_path, registered.realpath)
            if any(identity and identity in text for identity in identities):
                references[registered.realpath].add("LAUNCHD" if source == "plist" else "PROJECT")
    return True, references, len(files)


def _metadata_files(repository: Path) -> tuple[list[Path], bool]:
    roots = (
        repository / ".task-data",
        repository.parent / ".task-data",
        repository / ".fable",
        repository.parent / ".fable",
    )
    found: set[Path] = set()
    complete = True
    for root in roots:
        files, scanned = _walk_files(root, suffixes={".json", ".md"})
        complete = complete and scanned
        for path in files:
            name = path.name.lower()
            if (
                name in METADATA_NAMES
                or "receipt" in name
                or name.endswith(".active.json")
                or name.startswith(("active_", "active-"))
            ):
                found.add(path)
    return sorted(found), complete


def _scan_workspace_metadata(
    repository: Path, worktrees: Sequence[_RegisteredWorktree]
) -> tuple[bool, dict[str, dict[str, bool]], int, dict[str, int], int]:
    files, complete = _metadata_files(repository)
    unverified_reasons: Counter[str] = Counter()
    if not complete:
        unverified_reasons["WALK_INCOMPLETE"] += 1
    findings: dict[str, dict[str, bool]] = {
        item.realpath: {"preserve": False, "active": False} for item in worktrees
    }
    identities = {
        item.realpath: tuple(
            identity for identity in (item.registered_path, item.realpath) if identity
        )
        for item in worktrees
    }
    encoded_identities = {
        realpath: tuple(candidate.encode("utf-8") for candidate in candidates)
        for realpath, candidates in identities.items()
    }
    pattern_lengths = [
        len(candidate)
        for candidates in encoded_identities.values()
        for candidate in candidates
    ]
    pattern_lengths.extend(
        [len(b"IN_PROGRESS"), len(b"PRESERVE")]
    )
    overlap_size = max(pattern_lengths, default=1) - 1
    streamed_large_file_count = 0
    for path in files:
        try:
            if path.stat().st_size > 20 * 1024 * 1024:
                streamed_large_file_count += 1
                matched_paths: set[str] = set()
                preserve = False
                active = False
                overlap = b""
                with path.open("rb") as receipt:
                    while block := receipt.read(METADATA_SCAN_CHUNK_BYTES):
                        window = overlap + block
                        if PRESERVE_MARKER_BYTES_RE.search(window):
                            preserve = True
                        if ACTIVE_MARKER_BYTES_RE.search(window):
                            active = True
                        for realpath, candidates in encoded_identities.items():
                            if any(candidate in window for candidate in candidates):
                                matched_paths.add(realpath)
                        overlap = window[-overlap_size:] if overlap_size else b""
                for realpath in matched_paths:
                    findings[realpath]["preserve"] |= preserve
                    findings[realpath]["active"] |= active
                continue
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            complete = False
            unverified_reasons["READ_ERROR"] += 1
            continue
        preserve = bool(PRESERVE_MARKER_RE.search(text))
        active = bool(ACTIVE_MARKER_RE.search(text))
        for realpath, candidates in identities.items():
            if any(candidate in text for candidate in candidates):
                findings[realpath]["preserve"] = findings[realpath]["preserve"] or preserve
                findings[realpath]["active"] = findings[realpath]["active"] or active
    return (
        complete,
        findings,
        len(files),
        dict(sorted(unverified_reasons.items())),
        streamed_large_file_count,
    )


def _capacity_record(args: Sequence[str]) -> dict[str, object]:
    result = _invoke(args)
    if result is None or result.returncode != 0:
        return {"status": "UNAVAILABLE", "exit_code": None if result is None else result.returncode}
    return {"status": "RECORDED", "exit_code": result.returncode, "output": result.stdout.strip()}


def _parent_summaries(classifications: list[dict[str, object]]) -> list[dict[str, object]]:
    grouped: dict[str, list[dict[str, object]]] = defaultdict(list)
    for row in classifications:
        grouped[str(row["parent_directory"])].append(row)
    summaries: list[dict[str, object]] = []
    for parent, rows in sorted(grouped.items()):
        categories = Counter(str(row["category"]) for row in rows)
        holds = Counter(
            str(row["category"]) for row in rows if str(row["category"]).startswith("HOLD_")
        )
        releasable = sum(
            int(row["allocated_kib"])
            for row in rows
            if row["category"] == "APPROVE_CANDIDATE"
            and isinstance(row["allocated_kib"], int)
        )
        summaries.append(
            {
                "parent_directory": parent,
                "worktree_count": len(rows),
                "approve_candidate_count": categories.get("APPROVE_CANDIDATE", 0),
                "estimated_releasable_physical_kib": releasable,
                "hold_classifications": dict(sorted(holds.items())),
            }
        )
    return summaries


def scan_registered_worktrees(
    repository: Path,
    *,
    now: datetime | None = None,
    home: Path | None = None,
    extra_project_schedule_paths: Sequence[Path] = (),
) -> dict[str, object]:
    """Classify every registered worktree without changing Git or filesystem state."""
    repo = repository.resolve(strict=True)
    observed_at = _canonical_now(now)
    effective_home = home or Path(os.environ.get("HOME", ""))
    listing = _git(repo, "worktree", "list", "--porcelain")
    if listing is None or listing.returncode != 0:
        raise RuntimeError("git worktree list --porcelain could not be verified")
    worktrees = _parse_worktree_list(listing.stdout)
    main_root_result = _git(repo, "rev-parse", "--show-toplevel")
    if main_root_result is None or main_root_result.returncode != 0:
        raise RuntimeError("repository root could not be verified")
    main_root = _realpath(Path(main_root_result.stdout.strip()))

    ls_remote = _git(repo, "ls-remote", "--heads", "origin")
    remote_ok = ls_remote is not None and ls_remote.returncode == 0
    remote_heads = _parse_origin_heads(ls_remote.stdout) if remote_ok and ls_remote else {}
    remote_main = remote_heads.get("refs/heads/main")
    local_main = _origin_main(repo)
    remote_main_verified = bool(remote_ok and remote_main and local_main == remote_main)

    local_only = _git(repo, "log", "--branches", "--not", "--remotes", "--format=%H")
    local_only_ok = local_only is not None and local_only.returncode == 0
    local_only_commits = (
        len({line for line in local_only.stdout.splitlines() if line})
        if local_only_ok and local_only
        else None
    )

    schedule_ok, schedule_references, schedule_files_scanned = _scan_schedule_references(
        repo, effective_home, worktrees, extra_project_schedule_paths
    )
    (
        metadata_ok,
        metadata_findings,
        metadata_files_scanned,
        metadata_unverified_reasons,
        metadata_streamed_large_file_count,
    ) = _scan_workspace_metadata(repo, worktrees)
    official_database_directory = Path(main_root) / "data" / "databases"
    official_database_root = (
        _realpath(official_database_directory) if official_database_directory.exists() else ""
    )
    official_database_file_ids, official_database_scan_ok = _official_database_file_ids(
        official_database_directory
    )
    lsof_ok, open_paths = _check_open_files([item.realpath for item in worktrees])
    capacity = {
        "df_k_system_volumes_data": _capacity_record(("df", "-k", "/System/Volumes/Data")),
        "sysctl_vm_swapusage": _capacity_record(("sysctl", "vm.swapusage")),
    }
    capacity_ok = all(
        value.get("status") == "RECORDED"
        for value in capacity.values()
    )

    classifications: list[dict[str, object]] = []
    recent_cutoff = observed_at - timedelta(hours=6)
    for entry in worktrees:
        path = Path(entry.realpath)
        reasons: list[str] = []
        if entry.realpath == main_root:
            reasons.append("PRIMARY_WORKTREE")
        if not path.is_dir():
            reasons.append("WORKTREE_MISSING")
            allocated_kib, latest_ns, filesystem_ok, protected_data = 0, None, False, False
        else:
            untracked_files = _git(
                path,
                "ls-files",
                "--others",
                "--exclude-standard",
                "--directory",
                "-z",
            )
            ignored_files = _git(
                path,
                "ls-files",
                "--others",
                "--ignored",
                "--exclude-standard",
                "--directory",
                "-z",
            )
            git_file_lists_ok = (
                untracked_files is not None
                and untracked_files.returncode == 0
                and ignored_files is not None
                and ignored_files.returncode == 0
            )
            untracked_paths: set[str] = set()
            if (
                git_file_lists_ok
                and untracked_files is not None
                and ignored_files is not None
            ):
                untracked_paths = {
                    item.rstrip("/")
                    for item in (
                        untracked_files.stdout.split("\0")
                        + ignored_files.stdout.split("\0")
                    )
                    if item
                }
            allocated_kib, latest_ns, filesystem_ok, protected_data = _measure_tree(
                path,
                untracked_paths=untracked_paths,
                official_database_root=official_database_root,
                official_database_file_ids=official_database_file_ids,
            )
            filesystem_ok = filesystem_ok and git_file_lists_ok and official_database_scan_ok
            if not filesystem_ok:
                reasons.append("FILESYSTEM_UNVERIFIED")
        if path.is_dir():
            status = _git(path, "status", "--porcelain")
            if status is None or status.returncode != 0:
                reasons.append("STATUS_UNVERIFIED")
            elif status.stdout:
                reasons.append("DIRTY")
        if entry.locked:
            reasons.append("LOCKED")

        head = _worktree_head(path) if path.is_dir() else None
        branch_tip, branch_verified = (
            _worktree_branch_tip(path) if path.is_dir() else (None, False)
        )
        remote_state = "UNVERIFIED"
        origin_main_is_ancestor_of_head: bool | None = None
        head_is_ancestor_of_origin_main: bool | None = None
        if not remote_ok or head is None or not branch_verified:
            reasons.append("REMOTE_UNVERIFIED")
        else:
            if local_main is not None:
                head_is_ancestor_of_origin_main = _git_ancestor(repo, head, local_main)
                origin_main_is_ancestor_of_head = _git_ancestor(repo, local_main, head)
            worktree_tips = {head}
            if branch_tip is not None:
                worktree_tips.add(branch_tip)
            reachability = [
                _remote_reaches_head(repo, tip, remote_heads) for tip in sorted(worktree_tips)
            ]
            if any(result is False for result in reachability):
                reasons.append("UNPUSHED_COMMITS")
                remote_state = "HEAD_OR_BRANCH_TIP_NOT_REACHABLE_FROM_ADVERTISED_ORIGIN_HEADS"
            elif any(result is None for result in reachability):
                reasons.append("REMOTE_UNVERIFIED")
            else:
                remote_state = "HEAD_AND_BRANCH_TIP_REACHABLE_FROM_ADVERTISED_ORIGIN_HEADS"

        if not schedule_ok:
            reasons.append("SCHEDULE_UNVERIFIED")
        else:
            source_refs = schedule_references.get(entry.realpath, set())
            if "LAUNCHD" in source_refs:
                reasons.append("LAUNCHD_PROTECTED")
            if "PROJECT" in source_refs:
                reasons.append("SCHEDULE_PROTECTED")
        if not lsof_ok:
            reasons.append("LSOF_UNVERIFIED")
        elif entry.realpath in open_paths:
            reasons.append("ACTIVE_PROCESS")

        latest_mtime = _mtime_text(latest_ns)
        if latest_ns is not None:
            latest_dt = datetime.fromtimestamp(latest_ns / 1_000_000_000, UTC)
            if latest_dt >= recent_cutoff:
                reasons.append("RECENT_MODIFICATION")

        metadata = metadata_findings.get(entry.realpath, {"preserve": False, "active": False})
        if metadata["preserve"]:
            reasons.append("PRESERVE_RECEIPT")
        if metadata["active"]:
            reasons.append("ACTIVE_WORKSPACE_METADATA")
        if not metadata_ok:
            reasons.append("WORKSPACE_METADATA_UNVERIFIED")
        if not capacity_ok:
            reasons.append("CAPACITY_UNVERIFIED")
        if protected_data:
            reasons.append("PROTECTED_DATA")

        ordered_reasons = [reason for reason in HOLD_REASON_ORDER if reason in set(reasons)]
        category = f"HOLD_{ordered_reasons[0]}" if ordered_reasons else "APPROVE_CANDIDATE"
        classifications.append(
            {
                "registered_path": entry.registered_path,
                "realpath": entry.realpath,
                "parent_directory": str(Path(entry.realpath).parent),
                "HEAD": head,
                "branch_tip": branch_tip,
                "allocated_kib": allocated_kib if filesystem_ok else None,
                "latest_mtime": latest_mtime,
                "category": category,
                "hold_reasons": [f"HOLD_{reason}" for reason in ordered_reasons],
                "protected_data": protected_data,
                "locked": entry.locked,
                "dirty": "DIRTY" in reasons,
                "remote_state": remote_state,
                "origin_main_is_ancestor_of_head": origin_main_is_ancestor_of_head,
                "head_is_ancestor_of_origin_main": head_is_ancestor_of_origin_main,
                "schedule_reference": sorted(schedule_references.get(entry.realpath, set())),
                "active_process_open": entry.realpath in open_paths if lsof_ok else None,
                "preserve_receipt": metadata["preserve"],
                "active_workspace_metadata": metadata["active"],
            }
        )

    category_counts = Counter(str(row["category"]) for row in classifications)
    hold_reason_counts = Counter(
        reason
        for row in classifications
        for reason in cast(list[str], row["hold_reasons"])
    )
    plan: dict[str, object] = {
        "schema_version": 1,
        "observed_at": observed_at.isoformat().replace("+00:00", "Z"),
        "repository_realpath": _realpath(repo),
        "remote_verification": {
            "ls_remote_origin_exit_code": None if ls_remote is None else ls_remote.returncode,
            "advertised_origin_head_count": len(remote_heads),
            "origin_main_remote_head": remote_main,
            "origin_main_local_head": local_main,
            "origin_main_matches_remote": remote_main_verified,
            "local_only_branch_commit_count": local_only_commits,
        },
        "capacity_baseline": capacity,
        "schedule_scan": {
            "status": "VERIFIED" if schedule_ok else "UNVERIFIED",
            "files_scanned": schedule_files_scanned,
        },
        "workspace_metadata_scan": {
            "status": "VERIFIED" if metadata_ok else "UNVERIFIED",
            "files_scanned": metadata_files_scanned,
            "streamed_large_file_count": metadata_streamed_large_file_count,
            "unverified_reason_counts": metadata_unverified_reasons,
        },
        "process_scan": {"status": "VERIFIED" if lsof_ok else "UNVERIFIED"},
        "total_registered_worktrees": len(worktrees),
        "classified_count": len(classifications),
        "classification_counts": dict(sorted(category_counts.items())),
        "hold_reason_counts": dict(sorted(hold_reason_counts.items())),
        "classifications": classifications,
        "parent_summaries": _parent_summaries(classifications),
        "estimated_releasable_physical_kib": sum(
            int(row["allocated_kib"])
            for row in classifications
            if row["category"] == "APPROVE_CANDIDATE"
            and isinstance(row["allocated_kib"], int)
        ),
    }
    return json.loads(json.dumps(plan, ensure_ascii=False, sort_keys=True))


def write_worktree_plan(
    repository: Path,
    output_directory: Path,
    *,
    date_label: str,
    now: datetime | None = None,
    home: Path | None = None,
    extra_project_schedule_paths: Sequence[Path] = (),
) -> tuple[Path, Path, dict[str, object]]:
    """Write the JSON and Markdown evidence from one structured scan result."""
    plan = scan_registered_worktrees(
        repository,
        now=now,
        home=home,
        extra_project_schedule_paths=extra_project_schedule_paths,
    )
    canonical_payload = json.loads(json.dumps(plan, ensure_ascii=False, sort_keys=True))
    digest_input = json.dumps(
        canonical_payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    plan["plan_sha256"] = hashlib.sha256(digest_input).hexdigest()
    output_directory.mkdir(parents=True, exist_ok=True)
    json_path = output_directory / f"plan_worktree_{date_label}.json"
    markdown_path = output_directory / f"plan_worktree_{date_label}.md"
    json_path.write_text(
        json.dumps(plan, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    markdown_path.write_text(_render_markdown(plan), encoding="utf-8")
    return json_path, markdown_path, plan


def export_delete_list(plan: dict[str, object], output_path: Path) -> int:
    """Write only fully verified, unheld worktree paths for msa_delete preview."""
    classifications_value = plan.get("classifications")
    if not isinstance(classifications_value, list):
        raise ValueError("worktree plan has no classifications list")

    approved_paths: set[str] = set()
    for row_value in cast(list[object], classifications_value):
        if not isinstance(row_value, dict):
            continue
        row = cast(dict[str, object], row_value)
        if (
            row.get("category") not in {"APPROVE_CANDIDATE", "APPROVED_FOR_DELETE"}
            or row.get("hold_reasons") != []
            or row.get("protected_data") is not False
            or row.get("dirty") is not False
            or row.get("locked") is not False
            or row.get("remote_state")
            != "HEAD_AND_BRANCH_TIP_REACHABLE_FROM_ADVERTISED_ORIGIN_HEADS"
            or row.get("schedule_reference") != []
            or row.get("active_process_open") is not False
            or row.get("preserve_receipt") is not False
            or row.get("active_workspace_metadata") is not False
        ):
            continue
        realpath = row.get("realpath")
        if not isinstance(realpath, str) or not Path(realpath).is_absolute():
            continue
        approved_paths.add(os.path.normpath(realpath))

    paths = sorted(approved_paths)
    output_path.write_text("".join(f"{path}\n" for path in paths), encoding="utf-8")
    return len(paths)


def _render_markdown(plan: dict[str, object]) -> str:
    summaries_value = plan["parent_summaries"]
    categories_value = plan["classification_counts"]
    hold_reason_counts_value = plan["hold_reason_counts"]
    capacity_value = plan["capacity_baseline"]
    assert isinstance(summaries_value, list)
    assert isinstance(categories_value, dict)
    assert isinstance(capacity_value, dict)
    summaries = cast(list[dict[str, object]], summaries_value)
    categories = cast(dict[str, int], categories_value)
    hold_reason_counts = cast(dict[str, int], hold_reason_counts_value)
    capacity = cast(dict[str, dict[str, object]], capacity_value)
    df_json = json.dumps(capacity["df_k_system_volumes_data"], ensure_ascii=False, sort_keys=True)
    swap_json = json.dumps(capacity["sysctl_vm_swapusage"], ensure_ascii=False, sort_keys=True)
    lines = [
        "# Worktree collection plan",
        "",
        f"- Observed at: `{plan['observed_at']}`",
        f"- Plan SHA-256: `{plan['plan_sha256']}`",
        f"- Registered: **{plan['total_registered_worktrees']}**; "
        f"classified: **{plan['classified_count']}**",
        f"- Approved candidates: **{categories.get('APPROVE_CANDIDATE', 0)}**",
        f"- Estimated releasable physical KiB: **{plan['estimated_releasable_physical_kib']}**",
        "",
        "## Per parent directory",
        "",
        "| Parent directory | Worktrees | Candidates | Releasable KiB | HOLD classifications |",
        "|---|---:|---:|---:|---|",
    ]
    for summary in summaries:
        hold_counts = summary["hold_classifications"]
        lines.append(
            f"| `{summary['parent_directory']}` | {summary['worktree_count']} | "
            f"{summary['approve_candidate_count']} | "
            f"{summary['estimated_releasable_physical_kib']} | "
            f"`{json.dumps(hold_counts, ensure_ascii=False, sort_keys=True)}` |"
        )
    lines.extend(
        [
            "",
            "## HOLD totals",
            "",
        ]
    )
    for category, count in sorted(categories.items()):
        if category.startswith("HOLD_"):
            lines.append(f"- `{category}`: {count}")
    lines.extend(["", "## HOLD reason hits", ""])
    for reason, count in sorted(hold_reason_counts.items()):
        lines.append(f"- `{reason}`: {count}")
    lines.extend(
        [
            "",
            "## Capacity baseline",
            "",
            f"- `df -k /System/Volumes/Data`: `{df_json}`",
            f"- `sysctl vm.swapusage`: `{swap_json}`",
            "",
            "## Authorization draft",
            "",
            f"Owner 確認本計畫 SHA-256 為 `{plan['plan_sha256']}`, 並核對下列 "
            "`APPROVE_CANDIDATE` 精確路徑後, 可授權僅處理此雜湊綁定計畫列出的項目。",
            "",
            "本文件僅提供唯讀分類及估算。此計畫不執行任何刪除。",
            "",
            "## Classified worktrees",
            "",
            "| Realpath | HEAD | Category | Allocated KiB | Latest mtime | HOLD reasons |",
            "|---|---|---|---:|---|---|",
        ]
    )
    classifications_value = plan["classifications"]
    assert isinstance(classifications_value, list)
    classifications = cast(list[dict[str, object]], classifications_value)
    for row in classifications:
        hold_reasons = cast(list[str], row["hold_reasons"])
        reasons = ", ".join(hold_reasons)
        lines.append(
            f"| `{row['realpath']}` | `{row['HEAD'] or 'UNKNOWN'}` | `{row['category']}` | "
            f"{row['allocated_kib'] if row['allocated_kib'] is not None else 'UNKNOWN'} | "
            f"`{row['latest_mtime'] or 'UNKNOWN'}` | {reasons} |"
        )
    comparison_value = plan.get("r1_comparison")
    if isinstance(comparison_value, dict):
        comparison = cast(dict[str, object], comparison_value)
        metrics_value = comparison.get("metrics")
        if isinstance(metrics_value, list):
            lines.extend(
                [
                    "",
                    "## R1 vs R2",
                    "",
                    f"- R1 plan SHA-256: `{comparison.get('r1_plan_sha256', 'UNKNOWN')}`",
                    "",
                    "| Metric | R1 | R2 | Delta (R2 - R1) |",
                    "|---|---:|---:|---:|",
                ]
            )
            for metric in cast(list[dict[str, object]], metrics_value):
                lines.append(
                    f"| {metric.get('label', 'UNKNOWN')} | {metric.get('r1', 'UNKNOWN')} | "
                    f"{metric.get('r2', 'UNKNOWN')} | {metric.get('delta', 'UNKNOWN')} |"
                )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, type=Path)
    parser.add_argument("--output-dir", required=True, type=Path)
    parser.add_argument("--date-label", required=True)
    parser.add_argument(
        "--export-delete-list",
        type=Path,
        help="輸出無 hold 且未受保護的 worktree 絕對路徑清單供 msa_delete.py --from-list 預覽",
    )
    args = parser.parse_args(argv)
    json_path, markdown_path, plan = write_worktree_plan(
        args.repo,
        args.output_dir,
        date_label=args.date_label,
    )
    result: dict[str, object] = {
        "json_path": str(json_path),
        "markdown_path": str(markdown_path),
        "total_registered_worktrees": plan["total_registered_worktrees"],
        "classified_count": plan["classified_count"],
        "plan_sha256": plan["plan_sha256"],
    }
    if args.export_delete_list is not None:
        result["delete_list_path"] = str(args.export_delete_list)
        result["delete_list_count"] = export_delete_list(plan, args.export_delete_list)
    print(json.dumps(result, ensure_ascii=False, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
