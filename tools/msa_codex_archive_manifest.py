#!/usr/bin/env python3
"""Create a metadata-only manifest for Codex session archives.

Synthetic example::

    python tools/msa_codex_archive_manifest.py \
      --sessions-dir /tmp/sample/sessions \
      --archived-sessions-dir /tmp/sample/archived_sessions \
      --as-of 2026-12-14T12:00:00+08:00 \
      --output-dir /project/.task-data/_scratch/archive-manifest

The new output directory contains owner_options.md and manifest.json. The three
archived_before_{90,60,30}_days.txt path lists exist only when the scan is clean
and an injected lsof coverage probe validates the exact recursive query. The CLI
has no such probe by default, so an empty lsof result remains unknown and writes
no path lists. Input contents are never opened, decompressed, or hashed.
"""

# ruff: noqa: RUF001 -- Chinese owner reports use standard full-width punctuation.

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from collections import defaultdict
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TypedDict, cast
from zoneinfo import ZoneInfo

if __package__:
    from .msa_space_snapshot import private_size_for_path
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools.msa_space_snapshot import private_size_for_path


PROJECT_ROOT = Path(__file__).resolve().parents[1]
SCRATCH_ROOT = PROJECT_ROOT / ".task-data" / "_scratch"
TAIPEI = ZoneInfo("Asia/Taipei")
SCHEMA_VERSION = 1
UUID_PATTERN = re.compile(
    r"(?i)(?:^|[^0-9a-f])([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12})(?:$|[^0-9a-f])"
)
DAY_OPTIONS = (90, 60, 30)

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]
PrivateSizeMeasurer = Callable[[str | os.PathLike[str]], int]
LsofLocator = Callable[[str], str | None]


class MonthlyMetrics(TypedDict):
    count: int
    logical_bytes: int
    allocated_bytes: int


class RootMetrics(TypedDict):
    file_count: int
    monthly: dict[str, MonthlyMetrics]


class MatchPair(TypedDict):
    key: str
    sessions_paths: list[str]
    archived_paths: list[str]
    same_logical_size_pairs: int


class NameMatches(TypedDict):
    same_basename: list[MatchPair]
    same_jsonl_name_ignoring_zst: list[MatchPair]
    same_filename_uuid: list[MatchPair]
    unknown_names: dict[str, list[str]]
    content_identity_checked: bool


class LsofMetrics(TypedDict):
    status: str
    scope_path: str
    return_code: int | None
    open_paths: list[str]
    reason: str | None


@dataclass(frozen=True)
class LsofCoverageEvidence:
    """Independent evidence that an empty recursive lsof result was complete."""

    tool_path: str
    scope_path: str
    query_argv: tuple[str, ...]
    query_return_code: int
    output_complete: bool
    all_processes_visible: bool
    recursive_scope_verified: bool
    permission_errors_absent: bool

    def validates(
        self, executable: str, scope: Path, argv: Sequence[str], return_code: int
    ) -> bool:
        return (
            self.tool_path == executable
            and self.scope_path == str(scope)
            and self.query_argv == tuple(argv)
            and self.query_return_code == return_code
            and return_code in {0, 1}
            and self.output_complete
            and self.all_processes_visible
            and self.recursive_scope_verified
            and self.permission_errors_absent
        )


LsofCoverageProbe = Callable[
    [str, Path, Sequence[str], subprocess.CompletedProcess[str]],
    LsofCoverageEvidence | None,
]


class OptionMetrics(TypedDict):
    cutoff: str
    candidate_count: int
    candidate_logical_bytes: int
    candidate_allocated_bytes: int
    candidate_private_known_sum_bytes: int
    candidate_private_total_bytes: int | None
    candidate_private_unknown_count: int
    open_count: int | None
    preview_eligible_count: int | None
    preview_logical_bytes: int | None
    preview_allocated_bytes: int | None
    preview_private_known_sum_bytes: int | None
    preview_private_total_bytes: int | None
    preview_private_unknown_count: int | None
    preview_list_written: bool
    lsof_status: str
    incremental_candidate_count: int
    incremental_candidate_logical_bytes: int
    incremental_candidate_allocated_bytes: int
    incremental_candidate_private_known_sum_bytes: int
    incremental_candidate_private_total_bytes: int | None
    incremental_candidate_private_unknown_count: int
    incremental_preview_count: int | None
    incremental_preview_logical_bytes: int | None
    incremental_preview_allocated_bytes: int | None
    incremental_preview_private_known_sum_bytes: int | None
    incremental_preview_private_total_bytes: int | None
    incremental_preview_private_unknown_count: int | None


class LargestFile(TypedDict):
    path: str
    relative_path: str
    logical_bytes: int
    allocated_bytes: int
    mtime: str


class ManifestData(TypedDict):
    schema_version: int
    as_of: str
    timezone: str
    sessions_root: str
    archived_sessions_root: str
    sessions: RootMetrics
    archived_sessions: RootMetrics
    largest_files: list[LargestFile]
    name_matches: NameMatches
    lsof: LsofMetrics
    scan_errors: list[dict[str, str]]
    private_size_errors: list[dict[str, str]]
    options: dict[str, OptionMetrics]
    preview_lists_written: bool


class ManifestError(ValueError):
    """An input path or timestamp is outside the manifest contract."""


@dataclass(frozen=True)
class FileRecord:
    """Metadata collected with lstat and DirEntry.stat only."""

    path: str
    relative_path: str
    name: str
    mtime: dt.datetime
    mtime_ns: int
    size_bytes: int
    allocated_bytes: int
    device: int
    inode: int
    mode: int
    ctime_ns: int
    uuid: str | None

    def as_dict(self) -> dict[str, object]:
        return {
            "path": self.path,
            "relative_path": self.relative_path,
            "name": self.name,
            "mtime": self.mtime.isoformat(timespec="seconds"),
            "logical_bytes": self.size_bytes,
            "allocated_bytes": self.allocated_bytes,
            "uuid": self.uuid,
        }


@dataclass(frozen=True)
class LsofAssessment:
    status: str
    scope_path: str
    open_paths: frozenset[str]
    return_code: int | None
    reason: str | None

    @property
    def complete(self) -> bool:
        return self.status in {"clear", "occupied"}


def _absolute_path(path: str | os.PathLike[str]) -> Path:
    raw = os.fspath(path)
    try:
        raw.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ManifestError("path is not valid UTF-8 text") from exc
    if any(ord(character) < 32 or ord(character) == 127 for character in raw):
        raise ManifestError("path contains a control character")
    if not os.path.isabs(raw):
        raise ManifestError(f"path must be absolute: {raw}")
    return Path(os.path.abspath(raw))


def _safe_name(name: str) -> bool:
    if any(ord(character) < 32 or ord(character) == 127 for character in name):
        return False
    try:
        name.encode("utf-8")
    except UnicodeEncodeError:
        return False
    return True


def _display_path(path: Path) -> str:
    return _display_text(str(path))


def _display_text(value: str) -> str:
    return value.encode("utf-8", "backslashreplace").decode("utf-8")


def _markdown_cell(value: str) -> str:
    return value.replace("\\", "\\\\").replace("|", "\\|").replace("`", "\\`")


def _reject_symlink_components(path: Path, *, allow_missing_leaf: bool) -> None:
    current = Path(path.anchor)
    parts = path.parts[1:]
    for index, part in enumerate(parts):
        current = current / part
        try:
            info = current.lstat()
        except FileNotFoundError:
            if allow_missing_leaf and index == len(parts) - 1:
                return
            raise ManifestError(f"path component does not exist: {current}") from None
        except OSError as exc:
            raise ManifestError(f"cannot inspect path component {current}: {exc}") from exc
        if stat.S_ISLNK(info.st_mode):
            raise ManifestError(f"symlink path component is not allowed: {current}")


def _is_within(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
    except ValueError:
        return False
    return True


def _validate_paths(
    sessions_dir: str | os.PathLike[str],
    archived_sessions_dir: str | os.PathLike[str],
    output_dir: str | os.PathLike[str],
    scratch_root: str | os.PathLike[str],
) -> tuple[Path, Path, Path, Path]:
    sessions = _absolute_path(sessions_dir)
    archived = _absolute_path(archived_sessions_dir)
    output = _absolute_path(output_dir)
    scratch = _absolute_path(scratch_root)

    if sessions.name != "sessions" or archived.name != "archived_sessions":
        raise ManifestError("input roots must be named exactly sessions and archived_sessions")
    if sessions == archived or _is_within(sessions, archived) or _is_within(archived, sessions):
        raise ManifestError("input roots must be distinct, non-nested directories")
    if any(part.casefold() == "worktrees" for root in (sessions, archived) for part in root.parts):
        raise ManifestError("worktrees are outside this tool's scan scope")

    for root in (sessions, archived):
        _reject_symlink_components(root, allow_missing_leaf=False)
        try:
            info = root.lstat()
        except OSError as exc:
            raise ManifestError(f"cannot inspect input root {root}: {exc}") from exc
        if not stat.S_ISDIR(info.st_mode):
            raise ManifestError(f"input root is not a plain directory: {root}")

    _reject_symlink_components(scratch, allow_missing_leaf=False)
    if output == scratch or not _is_within(output, scratch):
        raise ManifestError(f"output directory must be below the scratch root: {scratch}")
    if any(_is_within(output, root) or _is_within(root, output) for root in (sessions, archived)):
        raise ManifestError("output directory must be separate from both input roots")
    _reject_symlink_components(output.parent, allow_missing_leaf=False)
    try:
        output.lstat()
    except FileNotFoundError:
        pass
    except OSError as exc:
        raise ManifestError(f"cannot inspect output path {output}: {exc}") from exc
    else:
        raise ManifestError(f"output directory already exists: {output}")

    return sessions, archived, output, scratch


def _file_uuid(name: str) -> str | None:
    match = UUID_PATTERN.search(name)
    return match.group(1).lower() if match else None


def _signature(info: os.stat_result) -> tuple[int, int, int, int, int, int]:
    return (
        info.st_dev,
        info.st_ino,
        info.st_mode,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _scan_tree(
    root: Path,
) -> tuple[list[FileRecord], dict[str, tuple[int, int, int, int, int, int]], list[dict[str, str]]]:
    records: list[FileRecord] = []
    signatures: dict[str, tuple[int, int, int, int, int, int]] = {}
    errors: list[dict[str, str]] = []
    pending = [root]

    while pending:
        directory = pending.pop()
        try:
            directory_info = directory.lstat()
            if not stat.S_ISDIR(directory_info.st_mode):
                errors.append({"path": _display_path(directory), "error": "directory changed type"})
                continue
            signatures[str(directory)] = _signature(directory_info)
            with os.scandir(directory) as iterator:
                entries = sorted(iterator, key=lambda item: item.name)
        except OSError as exc:
            errors.append(
                {
                    "path": _display_path(directory),
                    "error": f"{type(exc).__name__}: {_display_text(str(exc))}",
                }
            )
            continue

        child_directories: list[Path] = []
        for entry in entries:
            entry_path = Path(entry.path)
            try:
                info = entry.stat(follow_symlinks=False)
            except OSError as exc:
                errors.append(
                    {
                        "path": _display_path(entry_path),
                        "error": f"{type(exc).__name__}: {_display_text(str(exc))}",
                    }
                )
                continue
            if stat.S_ISLNK(info.st_mode):
                errors.append({"path": _display_path(entry_path), "error": "symlink entry skipped"})
                continue
            if not _safe_name(entry.name):
                signatures[str(entry_path)] = _signature(info)
                errors.append(
                    {"path": _display_path(entry_path), "error": "unsafe filename skipped"}
                )
                continue
            if stat.S_ISDIR(info.st_mode):
                child_directories.append(entry_path)
                continue
            if not stat.S_ISREG(info.st_mode):
                errors.append(
                    {"path": _display_path(entry_path), "error": "non-regular entry skipped"}
                )
                continue
            signatures[str(entry_path)] = _signature(info)
            relative = entry_path.relative_to(root).as_posix()
            records.append(
                FileRecord(
                    path=str(entry_path),
                    relative_path=relative,
                    name=entry.name,
                    mtime=dt.datetime.fromtimestamp(info.st_mtime, TAIPEI),
                    mtime_ns=info.st_mtime_ns,
                    size_bytes=info.st_size,
                    allocated_bytes=getattr(info, "st_blocks", 0) * 512,
                    device=info.st_dev,
                    inode=info.st_ino,
                    mode=info.st_mode,
                    ctime_ns=info.st_ctime_ns,
                    uuid=_file_uuid(entry.name),
                )
            )
        pending.extend(reversed(child_directories))

    records.sort(key=lambda record: record.path)
    return records, signatures, errors


def assess_lsof(
    archived_root: Path,
    *,
    command_runner: CommandRunner = subprocess.run,
    lsof_locator: LsofLocator = shutil.which,
    coverage_probe: LsofCoverageProbe | None = None,
    timeout_seconds: float = 60,
) -> LsofAssessment:
    executable = lsof_locator("lsof")
    if executable is None:
        return LsofAssessment(
            "unknown", str(archived_root), frozenset(), None, "lsof is unavailable"
        )

    argv = [executable, "-nP", "-Fpn", "+D", str(archived_root)]
    try:
        result = command_runner(
            argv,
            capture_output=True,
            text=True,
            check=False,
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired:
        return LsofAssessment("unknown", str(archived_root), frozenset(), None, "lsof timed out")
    except OSError as exc:
        return LsofAssessment(
            "unknown", str(archived_root), frozenset(), None, f"{type(exc).__name__}: {exc}"
        )

    if result.stderr.strip():
        return LsofAssessment(
            "unknown",
            str(archived_root),
            frozenset(),
            result.returncode,
            "lsof reported stderr; query coverage is incomplete",
        )
    returned_args: object = result.args
    args_match_scope = False
    if isinstance(returned_args, Sequence) and not isinstance(returned_args, str):
        returned_sequence = cast(Sequence[object], returned_args)
        args_match_scope = len(returned_sequence) == len(argv) and all(
            isinstance(actual, str) and actual == expected
            for actual, expected in zip(returned_sequence, argv, strict=True)
        )
    if not args_match_scope:
        return LsofAssessment(
            "unknown",
            str(archived_root),
            frozenset(),
            result.returncode,
            "lsof result does not match the complete requested scope",
        )
    if result.returncode == 1 and not result.stdout.strip():
        if coverage_probe is None:
            return LsofAssessment(
                "unknown",
                str(archived_root),
                frozenset(),
                1,
                "empty lsof result lacks independent complete-coverage evidence",
            )
        try:
            evidence = coverage_probe(executable, archived_root, argv, result)
        except (OSError, ValueError) as exc:
            return LsofAssessment(
                "unknown",
                str(archived_root),
                frozenset(),
                1,
                f"lsof coverage probe failed: {type(exc).__name__}: {exc}",
            )
        if evidence is None or not evidence.validates(
            executable, archived_root, argv, result.returncode
        ):
            return LsofAssessment(
                "unknown",
                str(archived_root),
                frozenset(),
                1,
                "lsof coverage evidence is missing, incomplete, or out of scope",
            )
        return LsofAssessment("clear", str(archived_root), frozenset(), 1, None)
    if result.returncode != 0 or not result.stdout.strip():
        return LsofAssessment(
            "unknown",
            str(archived_root),
            frozenset(),
            result.returncode,
            "unrecognized lsof result",
        )

    open_paths: set[str] = set()
    current_pid: str | None = None
    current_pid_has_path = False
    for line in result.stdout.splitlines():
        if not line:
            continue
        if line.startswith("p") and line[1:].isdigit():
            if current_pid is not None and not current_pid_has_path:
                return LsofAssessment(
                    "unknown",
                    str(archived_root),
                    frozenset(),
                    result.returncode,
                    "lsof output ended a process record without a path",
                )
            current_pid = line[1:]
            current_pid_has_path = False
            continue
        if not line.startswith("n") or current_pid is None:
            return LsofAssessment(
                "unknown",
                str(archived_root),
                frozenset(),
                result.returncode,
                "malformed lsof field output",
            )
        raw_path = line[1:]
        if not raw_path.startswith("/"):
            return LsofAssessment(
                "unknown",
                str(archived_root),
                frozenset(),
                result.returncode,
                "lsof returned a non-absolute path",
            )
        if not _safe_name(raw_path):
            return LsofAssessment(
                "unknown",
                str(archived_root),
                frozenset(),
                result.returncode,
                "lsof returned a path with unsafe characters",
            )
        candidate = Path(os.path.abspath(raw_path))
        if not _is_within(candidate, archived_root):
            return LsofAssessment(
                "unknown",
                str(archived_root),
                frozenset(),
                result.returncode,
                "lsof result escaped its query scope",
            )
        open_paths.add(str(candidate))
        current_pid_has_path = True

    if current_pid is not None and not current_pid_has_path:
        return LsofAssessment(
            "unknown",
            str(archived_root),
            frozenset(),
            result.returncode,
            "lsof output ended with an incomplete process record",
        )

    if not open_paths:
        return LsofAssessment(
            "unknown",
            str(archived_root),
            frozenset(),
            result.returncode,
            "lsof returned no file records",
        )
    if coverage_probe is None:
        return LsofAssessment(
            "unknown",
            str(archived_root),
            frozenset(open_paths),
            result.returncode,
            "positive lsof rows lack independent complete-coverage evidence",
        )
    try:
        evidence = coverage_probe(executable, archived_root, argv, result)
    except (OSError, ValueError, subprocess.SubprocessError) as exc:
        return LsofAssessment(
            "unknown",
            str(archived_root),
            frozenset(open_paths),
            result.returncode,
            f"lsof coverage probe failed: {type(exc).__name__}: {exc}",
        )
    if evidence is None or not evidence.validates(
        executable, archived_root, argv, result.returncode
    ):
        return LsofAssessment(
            "unknown",
            str(archived_root),
            frozenset(open_paths),
            result.returncode,
            "lsof coverage evidence is missing, incomplete, or out of scope",
        )
    return LsofAssessment("occupied", str(archived_root), frozenset(open_paths), 0, None)


def _check_unchanged(
    signatures: dict[str, tuple[int, int, int, int, int, int]],
) -> list[dict[str, str]]:
    errors: list[dict[str, str]] = []
    for raw_path, initial in signatures.items():
        path = Path(raw_path)
        try:
            current = path.lstat()
        except OSError as exc:
            errors.append(
                {
                    "path": _display_path(path),
                    "error": f"changed or unavailable: {type(exc).__name__}",
                }
            )
            continue
        if _signature(current) != initial:
            errors.append({"path": _display_path(path), "error": "metadata changed during scan"})
    return errors


def _file_groups(records: Sequence[FileRecord]) -> dict[str, list[FileRecord]]:
    grouped: dict[str, list[FileRecord]] = defaultdict(list)
    for record in records:
        grouped[record.name].append(record)
    return grouped


def _name_matches(sessions: Sequence[FileRecord], archived: Sequence[FileRecord]) -> NameMatches:
    left = _file_groups(sessions)
    right = _file_groups(archived)

    def pair_rows(
        left_groups: dict[str, list[FileRecord]], right_groups: dict[str, list[FileRecord]]
    ) -> list[MatchPair]:
        pairs: list[MatchPair] = []
        for name in sorted(left_groups.keys() & right_groups.keys()):
            pairs.append(
                {
                    "key": name,
                    "sessions_paths": [record.path for record in left_groups[name]],
                    "archived_paths": [record.path for record in right_groups[name]],
                    "same_logical_size_pairs": sum(
                        first.size_bytes == second.size_bytes
                        for first in left_groups[name]
                        for second in right_groups[name]
                    ),
                }
            )
        return pairs

    def normalized(records: Sequence[FileRecord]) -> dict[str, list[FileRecord]]:
        result: dict[str, list[FileRecord]] = defaultdict(list)
        for record in records:
            if record.name.endswith(".jsonl.zst"):
                result[record.name[:-4]].append(record)
            elif record.name.endswith(".jsonl"):
                result[record.name].append(record)
        return result

    def uuids(records: Sequence[FileRecord]) -> dict[str, list[FileRecord]]:
        result: dict[str, list[FileRecord]] = defaultdict(list)
        for record in records:
            if record.uuid is not None:
                result[record.uuid].append(record)
        return result

    jsonl_left = normalized(sessions)
    jsonl_right = normalized(archived)
    uuid_left = uuids(sessions)
    uuid_right = uuids(archived)
    unknown_names = {
        "sessions": [record.path for record in sessions if record.uuid is None],
        "archived_sessions": [record.path for record in archived if record.uuid is None],
    }
    return {
        "same_basename": pair_rows(left, right),
        "same_jsonl_name_ignoring_zst": pair_rows(jsonl_left, jsonl_right),
        "same_filename_uuid": pair_rows(uuid_left, uuid_right),
        "unknown_names": unknown_names,
        "content_identity_checked": False,
    }


def _monthly(records: Sequence[FileRecord]) -> dict[str, MonthlyMetrics]:
    values: dict[str, MonthlyMetrics] = defaultdict(
        lambda: {"count": 0, "logical_bytes": 0, "allocated_bytes": 0}
    )
    for record in records:
        month = record.mtime.strftime("%Y-%m")
        bucket = values[month]
        bucket["count"] = int(bucket["count"] or 0) + 1
        bucket["logical_bytes"] = int(bucket["logical_bytes"] or 0) + record.size_bytes
        bucket["allocated_bytes"] = int(bucket["allocated_bytes"] or 0) + record.allocated_bytes
    return dict(sorted(values.items()))


def _size_text(value: int | None) -> str:
    if value is None:
        return "未知"
    units = ("B", "KiB", "MiB", "GiB", "TiB")
    amount = float(value)
    for unit in units:
        if amount < 1024 or unit == units[-1]:
            return f"{amount:,.2f} {unit}"
        amount /= 1024
    return f"{amount:,.2f} TiB"


def _measure_private_sizes(
    candidates: Iterable[FileRecord], measurer: PrivateSizeMeasurer
) -> tuple[dict[str, int], list[dict[str, str]]]:
    values: dict[str, int] = {}
    errors: list[dict[str, str]] = []
    for record in candidates:
        try:
            size = measurer(record.path)
            if size < 0:
                raise ValueError("private size must not be negative")
            values[record.path] = size
        except (OSError, ValueError) as exc:
            errors.append({"path": record.path, "error": f"{type(exc).__name__}: {exc}"})
    return values, errors


def _option_summary(
    as_of: dt.datetime,
    archived: Sequence[FileRecord],
    lsof: LsofAssessment,
    private_sizes: dict[str, int],
    private_errors: Sequence[dict[str, str]],
    scan_errors: Sequence[dict[str, str]],
) -> tuple[dict[str, OptionMetrics], dict[int, list[FileRecord]]]:
    options: dict[str, OptionMetrics] = {}
    lists: dict[int, list[FileRecord]] = {}
    error_paths = {error["path"] for error in private_errors}
    previous_candidate_paths: set[str] = set()
    previous_preview_paths: set[str] = set()
    for days in DAY_OPTIONS:
        cutoff = as_of - dt.timedelta(days=days)
        candidates = [record for record in archived if record.mtime < cutoff]
        candidate_paths = {record.path for record in candidates}
        if not previous_candidate_paths <= candidate_paths:
            raise ManifestError("age candidate sets are not nested by cutoff")
        candidate_private = [
            private_sizes[path] for path in candidate_paths if path in private_sizes
        ]
        private_unknown = len(candidate_paths & error_paths)
        incremental_candidates = [
            record for record in candidates if record.path not in previous_candidate_paths
        ]
        incremental_candidate_paths = {record.path for record in incremental_candidates}
        incremental_private = [
            private_sizes[path] for path in incremental_candidate_paths if path in private_sizes
        ]
        incremental_private_unknown = len(incremental_candidate_paths & error_paths)
        previous_candidate_paths = candidate_paths
        eligible_private: list[int] = []
        eligible_private_unknown = 0
        eligible_private_total: int | None = None
        if lsof.complete and not scan_errors:
            eligible = [record for record in candidates if record.path not in lsof.open_paths]
            lists[days] = sorted(eligible, key=lambda record: record.path)
            eligible_paths = {record.path for record in eligible}
            if not previous_preview_paths <= eligible_paths:
                raise ManifestError("preview path sets are not nested by cutoff")
            eligible_private = [
                private_sizes[path] for path in eligible_paths if path in private_sizes
            ]
            eligible_private_unknown = len(eligible_paths & error_paths)
            eligible_private_total = (
                sum(eligible_private) if eligible_private_unknown == 0 else None
            )
            incremental_preview_paths = eligible_paths - previous_preview_paths
            incremental_preview_known = [
                private_sizes[path] for path in incremental_preview_paths if path in private_sizes
            ]
            incremental_preview_unknown = len(incremental_preview_paths & error_paths)
            incremental_preview_total: int | None = (
                sum(incremental_preview_known) if incremental_preview_unknown == 0 else None
            )
            incremental_preview_records = [
                record for record in eligible if record.path in incremental_preview_paths
            ]
            previous_preview_paths = eligible_paths
        else:
            eligible = []
            incremental_preview_records = []
            incremental_preview_known = []
            incremental_preview_unknown = 0
            incremental_preview_total = None

        options[str(days)] = {
            "cutoff": cutoff.isoformat(timespec="seconds"),
            "candidate_count": len(candidates),
            "candidate_logical_bytes": sum(record.size_bytes for record in candidates),
            "candidate_allocated_bytes": sum(record.allocated_bytes for record in candidates),
            "candidate_private_known_sum_bytes": sum(candidate_private),
            "candidate_private_total_bytes": None if private_unknown else sum(candidate_private),
            "candidate_private_unknown_count": private_unknown,
            "open_count": len(candidate_paths & lsof.open_paths) if lsof.complete else None,
            "preview_eligible_count": len(eligible) if lsof.complete and not scan_errors else None,
            "preview_logical_bytes": sum(record.size_bytes for record in eligible)
            if lsof.complete and not scan_errors
            else None,
            "preview_allocated_bytes": sum(record.allocated_bytes for record in eligible)
            if lsof.complete and not scan_errors
            else None,
            "preview_private_known_sum_bytes": sum(eligible_private)
            if lsof.complete and not scan_errors
            else None,
            "preview_private_total_bytes": eligible_private_total,
            "preview_private_unknown_count": eligible_private_unknown
            if lsof.complete and not scan_errors
            else None,
            "preview_list_written": lsof.complete and not scan_errors,
            "lsof_status": lsof.status,
            "incremental_candidate_count": len(incremental_candidates),
            "incremental_candidate_logical_bytes": sum(
                record.size_bytes for record in incremental_candidates
            ),
            "incremental_candidate_allocated_bytes": sum(
                record.allocated_bytes for record in incremental_candidates
            ),
            "incremental_candidate_private_known_sum_bytes": sum(incremental_private),
            "incremental_candidate_private_total_bytes": (
                None if incremental_private_unknown else sum(incremental_private)
            ),
            "incremental_candidate_private_unknown_count": incremental_private_unknown,
            "incremental_preview_count": (
                len(incremental_preview_records) if lsof.complete and not scan_errors else None
            ),
            "incremental_preview_logical_bytes": (
                sum(record.size_bytes for record in incremental_preview_records)
                if lsof.complete and not scan_errors
                else None
            ),
            "incremental_preview_allocated_bytes": (
                sum(record.allocated_bytes for record in incremental_preview_records)
                if lsof.complete and not scan_errors
                else None
            ),
            "incremental_preview_private_known_sum_bytes": (
                sum(incremental_preview_known) if lsof.complete and not scan_errors else None
            ),
            "incremental_preview_private_total_bytes": incremental_preview_total,
            "incremental_preview_private_unknown_count": (
                incremental_preview_unknown if lsof.complete and not scan_errors else None
            ),
        }
    return options, lists


def _render_report(data: ManifestData) -> str:
    sessions = data["sessions"]
    archived = data["archived_sessions"]
    matches = data["name_matches"]
    options = data["options"]
    lines = [
        "# Codex 封存候選中繼資料清單",
        "",
        f"觀測時間：{data['as_of']}（Asia/Taipei）",
        "",
        "只讀檔名、類型、邏輯大小、配置大小與修改時間。"
        "沒有讀取、解壓或雜湊輸入檔內容。路徑清單只在掃描完整、檔案未變，"
        "且 lsof 查詢範圍完整時建立。檔名或 UUID 相同不代表內容相同。",
        "",
        (
            f"掃描錯誤數：{len(data['scan_errors'])}。"
            f"APFS 私有大小錯誤數：{len(data['private_size_errors'])}。"
            f"lsof 狀態：{data['lsof']['status']}。"
        ),
        "",
        "## 每月統計",
        "",
        "|目錄|月份|檔數|邏輯大小|配置大小|",
        "|---|---:|---:|---:|---:|",
    ]
    for label, section in (("sessions", sessions), ("archived_sessions", archived)):
        for month, metrics in section["monthly"].items():
            lines.append(
                f"|{label}|{month}|{metrics['count']}|"
                f"{_size_text(metrics['logical_bytes'])}|{_size_text(metrics['allocated_bytes'])}|"
            )

    lines.extend(
        [
            "",
            "## 同名、JSONL 名稱與 UUID 比對",
            "",
            f"相同 basename：{len(matches.get('same_basename', []))} 組。",
            "忽略 .zst 後相同 JSONL 名稱："
            f"{len(matches.get('same_jsonl_name_ignoring_zst', []))} 組。",
            f"相同檔名 UUID：{len(matches.get('same_filename_uuid', []))} 組。",
            "同名清單只表示名稱欄位匹配，不檢查內容。未知名稱另列於 JSON。",
            "",
            "## 最大 20 個檔案",
            "",
            "|路徑|邏輯大小|配置大小|修改時間（台北）|",
            "|---|---:|---:|---|",
        ]
    )
    largest = data["largest_files"]
    for row in largest:
        lines.append(
            f"|`{_markdown_cell(row['path'])}`|{_size_text(row['logical_bytes'])}|"
            f"{_size_text(row['allocated_bytes'])}|{row['mtime']}|"
        )

    lines.extend(
        [
            "",
            "## 封存年齡選項",
            "",
            "三個門檻使用嚴格早於（mtime < cutoff），A 包含於 B、B 包含於 C，彼此不能相加。"
            "候選數包含尚未判定是否開啟的檔案。只有可供預覽的清單才排除已開啟的檔案。"
            "APFS 私有總量缺任何一筆時保留為未知，不把未知當零。",
            "",
            "|選項|截止時間|候選數|候選邏輯大小|候選 APFS 私有總量|"
            "開啟數|清單筆數|可供預覽 APFS 私有總量|清單|",
            "|---|---|---:|---:|---:|---:|---:|---:|---|",
        ]
    )
    for days, label in ((90, "A"), (60, "B"), (30, "C")):
        option = options[str(days)]
        list_text = (
            f"archived_before_{days}_days.txt" if option["preview_list_written"] else "未產生"
        )
        open_count = option["open_count"] if option["open_count"] is not None else "未知"
        eligible_count = (
            option["preview_eligible_count"]
            if option["preview_eligible_count"] is not None
            else "未知"
        )
        lines.append(
            f"|{label}（{days} 天）|{option['cutoff']}|{option['candidate_count']}|"
            f"{_size_text(option['candidate_logical_bytes'])}|"
            f"{_size_text(option['candidate_private_total_bytes'])}|"
            f"{open_count}|{eligible_count}|"
            f"{_size_text(option['preview_private_total_bytes'])}|{list_text}|"
        )
    lines.extend(
        [
            "",
            "### 門檻分組差額",
            "",
            "|新增區間|候選數|候選邏輯大小|候選 APFS 私有量|可預覽數|可預覽 APFS 私有量|",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    for days, band in ((90, "90 天以上 (A)"), (60, "60-90 天 (B-A)"), (30, "30-60 天 (C-B)")):
        option = options[str(days)]
        incremental_preview_count = option["incremental_preview_count"]
        lines.append(
            f"|{band}|{option['incremental_candidate_count']}|"
            f"{_size_text(option['incremental_candidate_logical_bytes'])}|"
            f"{_size_text(option['incremental_candidate_private_total_bytes'])}|"
            f"{incremental_preview_count if incremental_preview_count is not None else '未知'}|"
            f"{_size_text(option['incremental_preview_private_total_bytes'])}|"
        )
    lines.extend(
        [
            "",
            "## lsof 與錯誤",
            "",
            f"lsof 狀態：{data['lsof']['status']}。查詢範圍：`{data['lsof']['scope_path']}`。",
            "lsof 查詢結果若缺失、超時、有 stderr、回傳格式不完整或路徑超出範圍，"
            "空輸出只有在獨立覆蓋探針證明全 PID 可見、遞迴範圍完整且無權限錯誤時，"
            "才可確認未占用。CLI 未注入該探針時維持 unknown 並不產生清單。",
            (
                f"掃描錯誤：{len(data['scan_errors'])}。"
                f"APFS 私有大小錯誤：{len(data['private_size_errors'])}。"
            ),
            "",
            "## 前 20 名",
            "",
            "JSON 同時包含未知檔名、完整名稱配對、不同目錄的相對名稱、UUID 配對、"
            "逐項錯誤及每個年齡選項的候選與安全清單統計。",
            "",
        ]
    )
    return "\n".join(lines)


def _write_new_file(path: Path, content: str) -> None:
    flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY
    if hasattr(os, "O_NOFOLLOW"):
        flags |= os.O_NOFOLLOW
    descriptor = os.open(path, flags, 0o600)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        handle.write(content)
        handle.flush()
        os.fsync(handle.fileno())


def create_manifest(
    sessions_dir: str | os.PathLike[str],
    archived_sessions_dir: str | os.PathLike[str],
    as_of: dt.datetime,
    output_dir: str | os.PathLike[str],
    *,
    scratch_root: str | os.PathLike[str] = SCRATCH_ROOT,
    command_runner: CommandRunner = subprocess.run,
    lsof_locator: LsofLocator = shutil.which,
    coverage_probe: LsofCoverageProbe | None = None,
    private_size_measurer: PrivateSizeMeasurer = private_size_for_path,
) -> ManifestData:
    """Create a fresh manifest using filesystem metadata only."""
    if as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ManifestError("--as-of must include a timezone offset")
    as_of_taipei = as_of.astimezone(TAIPEI)
    sessions, archived, output, _scratch = _validate_paths(
        sessions_dir, archived_sessions_dir, output_dir, scratch_root
    )

    sessions_root_info = sessions.lstat()
    archived_root_info = archived.lstat()
    sessions_records, sessions_signatures, sessions_errors = _scan_tree(sessions)
    archived_records, archived_signatures, archived_errors = _scan_tree(archived)
    lsof = assess_lsof(
        archived,
        command_runner=command_runner,
        lsof_locator=lsof_locator,
        coverage_probe=coverage_probe,
    )

    candidate_records = [
        record
        for record in archived_records
        if any(record.mtime < as_of_taipei - dt.timedelta(days=days) for days in DAY_OPTIONS)
    ]
    private_sizes, private_errors = _measure_private_sizes(candidate_records, private_size_measurer)
    scan_errors = sessions_errors + archived_errors
    changed_errors = _check_unchanged(sessions_signatures | archived_signatures)
    if _signature(sessions.lstat()) != _signature(sessions_root_info):
        changed_errors.append({"path": str(sessions), "error": "input root changed during scan"})
    if _signature(archived.lstat()) != _signature(archived_root_info):
        changed_errors.append({"path": str(archived), "error": "input root changed during scan"})
    scan_errors.extend(changed_errors)

    options, preview_lists = _option_summary(
        as_of_taipei,
        archived_records,
        lsof,
        private_sizes,
        private_errors,
        scan_errors,
    )
    all_records = sessions_records + archived_records
    largest_records = sorted(
        all_records,
        key=lambda record: (-record.size_bytes, record.path),
    )[:20]
    largest: list[LargestFile] = [
        {
            "path": record.path,
            "relative_path": record.relative_path,
            "logical_bytes": record.size_bytes,
            "allocated_bytes": record.allocated_bytes,
            "mtime": record.mtime.isoformat(timespec="seconds"),
        }
        for record in largest_records
    ]
    data: ManifestData = {
        "schema_version": SCHEMA_VERSION,
        "as_of": as_of_taipei.isoformat(timespec="seconds"),
        "timezone": "Asia/Taipei",
        "sessions_root": str(sessions),
        "archived_sessions_root": str(archived),
        "sessions": {
            "file_count": len(sessions_records),
            "monthly": _monthly(sessions_records),
        },
        "archived_sessions": {
            "file_count": len(archived_records),
            "monthly": _monthly(archived_records),
        },
        "largest_files": largest,
        "name_matches": _name_matches(sessions_records, archived_records),
        "lsof": {
            "status": lsof.status,
            "scope_path": lsof.scope_path,
            "return_code": lsof.return_code,
            "open_paths": sorted(lsof.open_paths),
            "reason": lsof.reason,
        },
        "scan_errors": sorted(scan_errors, key=lambda error: (error["path"], error["error"])),
        "private_size_errors": sorted(
            private_errors, key=lambda error: (error["path"], error["error"])
        ),
        "options": options,
        "preview_lists_written": bool(preview_lists) and lsof.complete and not scan_errors,
    }

    output.mkdir(mode=0o700)
    _write_new_file(output / "owner_options.md", _render_report(data))
    json_safe = json.loads(json.dumps(data, ensure_ascii=False, sort_keys=True))
    _write_new_file(
        output / "manifest.json",
        json.dumps(json_safe, ensure_ascii=False, indent=2, sort_keys=True) + "\n",
    )
    if lsof.complete and not scan_errors:
        for days in DAY_OPTIONS:
            path_list = "".join(f"{record.path}\n" for record in preview_lists[days])
            _write_new_file(output / f"archived_before_{days}_days.txt", path_list)

    return data


def _parse_as_of(value: str) -> dt.datetime:
    try:
        parsed = dt.datetime.fromisoformat(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("use an ISO timestamp with a timezone offset") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise argparse.ArgumentTypeError("timestamp must include a timezone offset")
    return parsed


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--sessions-dir", required=True, type=Path)
    parser.add_argument("--archived-sessions-dir", required=True, type=Path)
    parser.add_argument("--as-of", required=True, type=_parse_as_of)
    parser.add_argument("--output-dir", required=True, type=Path)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        data = create_manifest(
            args.sessions_dir,
            args.archived_sessions_dir,
            args.as_of,
            args.output_dir,
        )
    except (ManifestError, OSError) as exc:
        print(f"manifest failed: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    print(
        json.dumps(
            {
                "output_dir": str(args.output_dir),
                "sessions_files": data["sessions"]["file_count"],
                "archived_sessions_files": data["archived_sessions"]["file_count"],
                "lsof_status": data["lsof"]["status"],
                "scan_error_count": len(data["scan_errors"]),
                "preview_lists_written": data["preview_lists_written"],
            },
            ensure_ascii=False,
        )
    )
    if data["scan_errors"] or data["lsof"]["status"] not in {"clear", "occupied"}:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
