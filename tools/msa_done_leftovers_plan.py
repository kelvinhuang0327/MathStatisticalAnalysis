#!/usr/bin/env python3
"""Aggregate CLEAR_CANDIDATE entries from DONE records into a verified Owner delete list.

This tool is strictly read-only with respect to task artifacts: it never deletes,
moves, or modifies scanned files and never invokes ``msa_delete.py --execute``.
Only non-clone regular files that pass path/metadata checks and receive an explicit
allow decision from ``tools/msa_delete.py --from-list`` preview are written to
``owner-delete.txt``.
"""

# Traditional Chinese CLI copy intentionally uses full-width punctuation.
# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import contextlib
import json
import os
import re
import shlex
import stat
import subprocess
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path, PurePosixPath
from typing import cast
from zoneinfo import ZoneInfo

if __package__:
    from .msa_space_snapshot import private_size_for_path as _default_private_size_for_path
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools.msa_space_snapshot import private_size_for_path as _default_private_size_for_path

TAIPEI = ZoneInfo("Asia/Taipei")
DEFAULT_DAYS = 14
PREVIEW_TIMEOUT_SECONDS = 300
SCHEMA_VERSION = 1
TARGET_CLASSIFICATION = "CLEAR_CANDIDATE"
HOLDER_JSON_SUFFIX = ".holder.json"
SQLITE_SIDECAR_SUFFIXES = ("-journal", "-wal", "-shm")
CLONE_GROUP_HINT = (
    "受管 APFS 複本；單刪可能只回收 0 GiB，請改用 "
    "tools/msa_clone_group_reclaim.py 或 tools/msa_scratch_clone_guard.py（holders / release）。"
)
ESTIMATE_DISCLAIMER = (
    "APFS 私有大小為估計值（非實際回收量）；共用區塊與移至 Trash 後可能尚未釋放，"
    "實際回收空間以執行後 df 差值為準。"
)

_RUN_GUARD_DATE_RE = re.compile(r"^run-guard-(\d{4})-?(\d{2})-?(\d{2})$")
_ITEM_HEADER_RE = re.compile(r"^(?:\[\d+/\d+\]\s+)?目標：(.+)$")
_DECISION_ALLOW_PREFIX = "安全判斷：允許；"
_DECISION_BLOCK_PREFIX = "安全判斷：擋下；"
_RESULT_PREVIEW_ALLOWED = "結果：預覽，尚未改動目標"
_LOGICAL_SIZE_PREFIX = "邏輯大小："
_PRIVATE_SIZE_PREFIX = "APFS 私有大小（刪除後至少可回收）："
_SUMMARY_PREFIX = "批次摘要："

PrivateSizeFn = Callable[[Path], int]
PreviewRunner = Callable[..., subprocess.CompletedProcess[str]]


@dataclass(frozen=True)
class PreviewDecision:
    target: str
    allowed: bool
    reason: str
    logical_size_text: str | None = None
    private_size_text: str | None = None
    result_confirmed: bool = False


@dataclass(frozen=True)
class PreviewOutcome:
    invoked: bool
    command: list[str] | None
    returncode: int | None
    summary_line: str | None
    stderr: str | None
    error: str | None
    decisions: dict[str, PreviewDecision]
    ambiguous_targets: tuple[str, ...]


def _positive_int(value: str) -> int:
    try:
        parsed = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("must be a positive integer") from exc
    if parsed < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _reject_constant(token: str) -> object:
    raise ValueError(f"non-standard JSON constant: {token}")


def _load_json_strict(path: Path) -> tuple[dict[str, object] | None, str | None]:
    """Read a regular non-symlink JSON object, rejecting duplicate keys."""
    try:
        info = os.lstat(path)
    except FileNotFoundError:
        return None, "missing_file"
    except OSError as exc:
        return None, f"lstat_error:{exc}"
    if stat.S_ISLNK(info.st_mode):
        return None, "symlink_rejected"
    if not stat.S_ISREG(info.st_mode):
        return None, "not_a_regular_file"
    try:
        raw_text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return None, f"read_error:{exc}"
    try:
        parsed: object = json.loads(
            raw_text,
            object_pairs_hook=_no_duplicate_keys,
            parse_constant=_reject_constant,
        )
    except (json.JSONDecodeError, ValueError) as exc:
        return None, f"invalid_json:{exc}"
    if not isinstance(parsed, dict):
        return None, "json_not_object"
    return cast(dict[str, object], parsed), None


def _parse_iso_datetime(raw: object) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(UTC)


def _date_from_run_guard_dir(name: str) -> datetime | None:
    match = _RUN_GUARD_DATE_RE.match(name)
    if match is None:
        return None
    year, month, day = (int(group) for group in match.groups())
    try:
        return datetime(year, month, day, tzinfo=TAIPEI).astimezone(UTC)
    except ValueError:
        return None


def _contains_control_chars(value: str) -> bool:
    return any(ch in value for ch in ("\x00", "\n", "\r"))


def _check_no_symlinks_below(root: Path, relative: Path) -> str | None:
    """Ensure every existing path component strictly below ``root`` is not a symlink."""
    current = root
    for part in relative.parts:
        current = current / part
        try:
            info = os.lstat(current)
        except FileNotFoundError:
            return None
        except OSError as exc:
            return f"lstat_error:{exc}"
        if stat.S_ISLNK(info.st_mode):
            return f"symlink_rejected:{current}"
    return None


def _validate_output_root(
    raw_output_root: object, scratch_root: Path
) -> tuple[Path | None, str | None]:
    if not isinstance(raw_output_root, str) or not raw_output_root:
        return None, "invalid_output_root_path"
    if _contains_control_chars(raw_output_root):
        return None, "output_root_contains_control_chars"
    raw_path = Path(raw_output_root)
    if not raw_path.is_absolute():
        return None, "output_root_not_absolute"
    if ".." in raw_path.parts:
        return None, "output_root_path_traversal"
    norm_scratch = Path(os.path.normpath(os.fspath(scratch_root)))
    norm_root = Path(os.path.normpath(raw_output_root))
    try:
        rel = norm_root.relative_to(norm_scratch)
    except ValueError:
        return None, "output_root_outside_scratch"
    if rel == Path("."):
        return None, "output_root_is_scratch_root"
    symlink_error = _check_no_symlinks_below(norm_scratch, rel)
    if symlink_error is not None:
        return None, symlink_error
    return norm_root, None


def _validate_relative_path(raw_rel: object) -> tuple[Path | None, str | None]:
    if not isinstance(raw_rel, str) or not raw_rel:
        return None, "invalid_relative_path"
    if _contains_control_chars(raw_rel):
        return None, "relative_path_contains_control_chars"
    if "\\" in raw_rel:
        return None, "relative_path_contains_backslash"
    posix = PurePosixPath(raw_rel)
    if posix.is_absolute() or raw_rel.startswith("/"):
        return None, "relative_path_is_absolute"
    segments = raw_rel.split("/")
    if any(seg in {"", "."} for seg in segments):
        return None, "relative_path_invalid_segment"
    if any(seg == ".." for seg in segments):
        return None, "relative_path_traversal"
    return Path(*segments), None


def _resolve_candidate_path(
    output_root: Path,
    relative_path: Path,
    scratch_root: Path,
) -> tuple[Path | None, str | None]:
    norm_scratch = Path(os.path.normpath(os.fspath(scratch_root)))
    norm_candidate = Path(os.path.normpath(os.fspath(output_root / relative_path)))
    try:
        rel_to_scratch = norm_candidate.relative_to(norm_scratch)
    except ValueError:
        return None, "candidate_outside_scratch"
    if rel_to_scratch == Path("."):
        return None, "candidate_is_scratch_root"
    symlink_error = _check_no_symlinks_below(norm_scratch, rel_to_scratch)
    if symlink_error is not None:
        return None, symlink_error
    return norm_candidate, None


def _holder_sidecar_candidates(path: Path) -> list[Path]:
    candidates = [Path(f"{path}{HOLDER_JSON_SUFFIX}")]
    for suffix in SQLITE_SIDECAR_SUFFIXES:
        if path.name.endswith(suffix):
            base_name = path.name[: -len(suffix)]
            if base_name:
                candidates.append(path.with_name(f"{base_name}{HOLDER_JSON_SUFFIX}"))
            break
    return candidates


def _clone_marker_reason(
    path: Path,
    scratch_root: Path,
    managed_clone_paths: frozenset[str],
) -> str | None:
    norm_path = os.path.normpath(os.fspath(path))
    if norm_path in managed_clone_paths:
        return "listed_in_managed_clone_list"
    if path.name.endswith(HOLDER_JSON_SUFFIX):
        return "is_holder_sidecar"
    for sidecar in _holder_sidecar_candidates(path):
        if os.path.lexists(sidecar):
            return f"holder_sidecar_exists:{sidecar.name}"
    norm_scratch = Path(os.path.normpath(os.fspath(scratch_root)))
    try:
        rel = Path(norm_path).relative_to(norm_scratch)
    except ValueError:
        return None
    for part in rel.parts[:-1]:
        folded = part.casefold()
        if folded.startswith(".msa-") and "clone" in folded:
            return f"inside_clone_directory:{part}"
    return None


def _load_clone_lists(clone_list_paths: Sequence[Path]) -> frozenset[str]:
    found: set[str] = set()
    for list_path in clone_list_paths:
        text = list_path.read_text(encoding="utf-8")
        for line in text.splitlines():
            value = line.strip()
            if not value or value.startswith("#"):
                continue
            if _contains_control_chars(value):
                raise ValueError(f"clone list contains control chars: {list_path}")
            candidate = Path(value)
            if not candidate.is_absolute():
                raise ValueError(f"clone list contains non-absolute path: {value}")
            found.add(os.path.normpath(value))
    return frozenset(found)


def _measure_private_bytes(
    path: Path,
    private_size_fn: PrivateSizeFn,
) -> tuple[int | None, str, str | None]:
    try:
        measured = cast(object, private_size_fn(path))
    except Exception as exc:
        return None, "UNKNOWN", f"{type(exc).__name__}: {exc}"
    if isinstance(measured, bool) or not isinstance(measured, int) or measured < 0:
        return None, "UNKNOWN", f"invalid_private_size:{measured!r}"
    return measured, "OK", None


def _format_bytes(num_bytes: int | None) -> str:
    if num_bytes is None:
        return "UNKNOWN"
    gib = 1024**3
    mib = 1024**2
    kib = 1024
    if num_bytes >= gib:
        return f"{num_bytes / gib:.2f} GiB"
    if num_bytes >= mib:
        return f"{num_bytes / mib:.2f} MiB"
    if num_bytes >= kib:
        return f"{num_bytes / kib:.2f} KiB"
    return f"{num_bytes} B"


def _default_preview_runner(
    argv: Sequence[str],
    *,
    cwd: Path,
    timeout: int = PREVIEW_TIMEOUT_SECONDS,
) -> subprocess.CompletedProcess[str]:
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


def parse_msa_delete_preview(
    stdout: str,
) -> tuple[dict[str, PreviewDecision], list[str], str | None]:
    """Parse ``tools/msa_delete.py --from-list`` preview stdout conservatively."""
    decisions: dict[str, PreviewDecision] = {}
    ambiguous: set[str] = set()
    summary_line: str | None = None

    current_target: str | None = None
    current_allowed: bool | None = None
    current_reason = ""
    current_logical: str | None = None
    current_private: str | None = None
    current_result_confirmed = False

    def flush_current() -> None:
        nonlocal current_target, current_allowed, current_reason
        nonlocal current_logical, current_private, current_result_confirmed
        if current_target is None:
            return
        normalized = os.path.normpath(current_target)
        allowed = bool(current_allowed is True and current_result_confirmed)
        reason = current_reason
        if current_allowed is None:
            reason = reason or "preview_decision_line_missing"
        elif current_allowed and not current_result_confirmed:
            reason = reason or "preview_result_line_missing"
        entry = PreviewDecision(
            target=normalized,
            allowed=allowed,
            reason=reason,
            logical_size_text=current_logical,
            private_size_text=current_private,
            result_confirmed=current_result_confirmed,
        )
        if normalized in decisions:
            ambiguous.add(normalized)
        else:
            decisions[normalized] = entry
        current_target = None
        current_allowed = None
        current_reason = ""
        current_logical = None
        current_private = None
        current_result_confirmed = False

    for raw_line in stdout.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith(_SUMMARY_PREFIX):
            flush_current()
            summary_line = line
            continue
        header = _ITEM_HEADER_RE.match(line)
        if header is not None:
            flush_current()
            current_target = header.group(1).strip()
            continue
        if current_target is None:
            continue
        if line.startswith(_LOGICAL_SIZE_PREFIX):
            current_logical = line.removeprefix(_LOGICAL_SIZE_PREFIX).strip()
        elif line.startswith(_PRIVATE_SIZE_PREFIX):
            current_private = line.removeprefix(_PRIVATE_SIZE_PREFIX).strip()
        elif line.startswith(_DECISION_ALLOW_PREFIX):
            current_allowed = True
            current_reason = line.removeprefix(_DECISION_ALLOW_PREFIX).strip()
        elif line.startswith(_DECISION_BLOCK_PREFIX):
            current_allowed = False
            current_reason = line.removeprefix(_DECISION_BLOCK_PREFIX).strip()
        elif line == _RESULT_PREVIEW_ALLOWED:
            current_result_confirmed = True

    flush_current()
    for target in ambiguous:
        decisions.pop(target, None)
    return decisions, sorted(ambiguous), summary_line


def _run_msa_delete_preview(
    candidate_paths: Sequence[str],
    *,
    repo_root: Path,
    python_executable: Path,
    msa_delete_script: Path,
    preview_runner: PreviewRunner,
) -> PreviewOutcome:
    if not candidate_paths:
        return PreviewOutcome(
            invoked=False,
            command=None,
            returncode=None,
            summary_line=None,
            stderr=None,
            error=None,
            decisions={},
            ambiguous_targets=(),
        )

    with tempfile.TemporaryDirectory(prefix="msa-done-leftovers-") as temp_dir:
        list_file = Path(temp_dir) / "candidates.txt"
        list_file.write_text("\n".join(candidate_paths) + "\n", encoding="utf-8")
        argv = [
            os.fspath(python_executable),
            "-B",
            os.fspath(msa_delete_script),
            "--from-list",
            os.fspath(list_file),
        ]
        # Hard invariant: preview must never execute or force deletion.
        if "--execute" in argv or "--force" in argv:
            raise RuntimeError("refusing to invoke msa_delete with --execute or --force")
        try:
            proc = preview_runner(argv, cwd=repo_root, timeout=PREVIEW_TIMEOUT_SECONDS)
        except (OSError, subprocess.SubprocessError) as exc:
            return PreviewOutcome(
                invoked=True,
                command=argv,
                returncode=None,
                summary_line=None,
                stderr=None,
                error=f"{type(exc).__name__}: {exc}",
                decisions={},
                ambiguous_targets=(),
            )
    stderr_text = proc.stderr.strip() or None
    if proc.returncode != 0:
        return PreviewOutcome(
            invoked=True,
            command=argv,
            returncode=proc.returncode,
            summary_line=None,
            stderr=stderr_text,
            error=f"msa_delete_preview_exited_{proc.returncode}",
            decisions={},
            ambiguous_targets=(),
        )
    decisions, ambiguous, summary_line = parse_msa_delete_preview(proc.stdout)
    return PreviewOutcome(
        invoked=True,
        command=argv,
        returncode=proc.returncode,
        summary_line=summary_line,
        stderr=stderr_text,
        error=None,
        decisions=decisions,
        ambiguous_targets=tuple(ambiguous),
    )


def _discover_done_files(scratch_root: Path) -> list[tuple[Path, Path]]:
    """Find ``run-guard-*/<task>/DONE`` files without following symlinks."""
    discovered: list[tuple[Path, Path]] = []
    if not scratch_root.is_dir():
        return discovered
    try:
        top_entries = sorted(os.scandir(scratch_root), key=lambda entry: entry.name)
    except OSError:
        return discovered

    for top in top_entries:
        if not top.name.startswith("run-guard-"):
            continue
        try:
            top_stat = top.stat(follow_symlinks=False)
        except OSError:
            continue
        if not stat.S_ISDIR(top_stat.st_mode):
            continue
        run_guard_dir = Path(top.path)
        for current, dirnames, filenames in os.walk(run_guard_dir, followlinks=False):
            dirnames.sort()
            if "DONE" in filenames:
                discovered.append((run_guard_dir, Path(current) / "DONE"))
    discovered.sort(key=lambda pair: os.fspath(pair[1]))
    return discovered


def _invalid_item(
    *,
    done_path: Path,
    scratch_root: Path,
    task_code: str,
    relative_path: str | None,
    recorded_bytes: int | None,
    reason: str,
) -> dict[str, object]:
    return {
        "task_code": task_code,
        "done_record": _display_relative(done_path, scratch_root),
        "relative_path": relative_path,
        "path": None,
        "classification": "SKIP_INVALID",
        "reason": reason,
        "recorded_bytes": recorded_bytes,
        "logical_bytes": None,
        "private_bytes": None,
        "private_size_status": "UNKNOWN",
        "private_size_reason": None,
        "msa_delete_preview": None,
        "reminder": None,
    }


def _display_relative(path: Path, root: Path) -> str:
    try:
        return path.relative_to(root).as_posix()
    except ValueError:
        return os.fspath(path)


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp_name, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp_name)
        raise


def build_owner_command(
    *,
    python_executable: Path,
    msa_delete_script: Path,
    owner_delete_list: Path,
) -> str:
    argv = [
        os.path.abspath(os.fspath(python_executable)),
        "-B",
        os.path.abspath(os.fspath(msa_delete_script)),
        "--execute",
        "--from-list",
        os.path.abspath(os.fspath(owner_delete_list)),
    ]
    if "--force" in argv:
        raise RuntimeError("owner command must never include --force")
    return shlex.join(argv)


def _size_rollup(items: Sequence[dict[str, object]]) -> dict[str, object]:
    logical_total = 0
    private_known_sum = 0
    private_unknown_count = 0
    for item in items:
        logical = item.get("logical_bytes")
        if isinstance(logical, int) and not isinstance(logical, bool):
            logical_total += logical
        private = item.get("private_bytes")
        if isinstance(private, int) and not isinstance(private, bool):
            private_known_sum += private
        else:
            private_unknown_count += 1
    private_complete = private_unknown_count == 0
    private_total: int | None = private_known_sum if private_complete else None
    return {
        "logical_bytes": logical_total,
        "logical_display": _format_bytes(logical_total),
        "private_bytes_known_sum": private_known_sum,
        "private_bytes_known_sum_display": _format_bytes(private_known_sum),
        "private_bytes_unknown_count": private_unknown_count,
        "private_bytes_complete": private_complete,
        "private_bytes_total": private_total,
        "private_bytes_display": (
            _format_bytes(private_total)
            if private_complete
            else f"UNKNOWN (known_sum={_format_bytes(private_known_sum)}, "
            f"unknown_count={private_unknown_count})"
        ),
    }


def _small_files_snapshot(value: object) -> dict[str, object] | None:
    """Validate informational completion-time totals, never a deletion candidate."""
    if not isinstance(value, dict):
        return None
    data = cast(dict[str, object], value)
    count, size = data.get("file_count"), data.get("logical_bytes")
    limit, remaining = data.get("file_limit_bytes"), data.get("remaining_groups")
    groups = data.get("groups")
    if (
        type(count) is not int
        or count < 0
        or type(size) is not int
        or size < 0
        or type(limit) is not int
        or limit <= 0
        or type(remaining) is not int
        or remaining < 0
        or not isinstance(groups, list)
        or len(cast(list[object], groups)) > 20
        or (remaining > 0 and len(cast(list[object], groups)) != 20)
        or size > count * (limit - 1)
    ):
        return None
    cleaned: list[dict[str, object]] = []
    seen: set[tuple[str, str]] = set()
    for entry in cast(list[object], groups):
        if not isinstance(entry, dict):
            return None
        group = cast(dict[str, object], entry)
        directory, classification = group.get("directory"), group.get("classification")
        files, logical = group.get("files"), group.get("logical_bytes")
        if (
            not isinstance(directory, str)
            or not directory
            or _contains_control_chars(directory)
            or (directory != "." and (
                _validate_relative_path(directory)[0] is None or "/" in directory
            ))
            or classification not in ("UNREVIEWED", "RETAINED", "WAITING_MERGE")
            or type(files) is not int
            or files <= 0
            or type(logical) is not int
            or logical < 0
            or logical > files * (limit - 1)
            or (directory, cast(str, classification)) in seen
        ):
            return None
        seen.add((directory, cast(str, classification)))
        cleaned.append(
            {
                "directory": directory,
                "classification": classification,
                "files": files,
                "logical_bytes": logical,
            }
        )
    represented_count = sum(cast(int, entry["files"]) for entry in cleaned)
    represented_size = sum(cast(int, entry["logical_bytes"]) for entry in cleaned)
    if represented_count > count or represented_size > size:
        return None
    if remaining == 0 and (represented_count != count or represented_size != size):
        return None
    return {
        "file_count": count,
        "logical_bytes": size,
        "file_limit_bytes": limit,
        "groups": cleaned,
        "remaining_groups": remaining,
    }


def build_plan(
    *,
    repo_root: Path,
    scratch_root: Path,
    output_dir: Path,
    days: int = DEFAULT_DAYS,
    clone_list_paths: Sequence[Path] = (),
    python_executable: Path | None = None,
    msa_delete_script: Path | None = None,
    private_size_fn: PrivateSizeFn = _default_private_size_for_path,
    preview_runner: PreviewRunner = _default_preview_runner,
    now: datetime | None = None,
) -> dict[str, object]:
    if days < 1:
        raise ValueError("days must be a positive integer")
    current_time = (now or datetime.now(UTC)).astimezone(UTC)
    cutoff = current_time - timedelta(days=days)
    norm_repo = Path(os.path.abspath(os.fspath(repo_root)))
    norm_scratch = Path(os.path.abspath(os.fspath(scratch_root)))
    norm_output_dir = Path(os.path.abspath(os.fspath(output_dir)))
    active_python = (
        Path(os.path.abspath(os.fspath(python_executable)))
        if python_executable is not None
        else _default_python(norm_repo)
    )
    active_msa_delete = (
        Path(os.path.abspath(os.fspath(msa_delete_script)))
        if msa_delete_script is not None
        else norm_repo / "tools" / "msa_delete.py"
    )
    managed_clone_paths = _load_clone_lists(clone_list_paths)

    done_entries = _discover_done_files(norm_scratch)
    items: list[dict[str, object]] = []
    invalid_done_records: list[dict[str, object]] = []
    excluded_counts: Counter[str] = Counter()
    done_in_window = 0
    done_skipped_old = 0
    done_invalid = 0
    seen_paths: set[str] = set()
    preview_candidates: list[dict[str, object]] = []
    small_snapshots: list[dict[str, object]] = []
    small_missing = 0
    small_invalid = 0

    for run_guard_dir, done_path in done_entries:
        task_code = done_path.parent.name
        done_data, done_error = _load_json_strict(done_path)
        if done_data is None:
            reason = f"done_invalid:{done_error}"
            done_invalid += 1
            invalid_done_records.append(
                {
                    "task_code": task_code,
                    "done_record": _display_relative(done_path, norm_scratch),
                    "reason": reason,
                }
            )
            items.append(
                _invalid_item(
                    done_path=done_path,
                    scratch_root=norm_scratch,
                    task_code=task_code,
                    relative_path=None,
                    recorded_bytes=None,
                    reason=reason,
                )
            )
            continue

        code_field = done_data.get("code")
        if isinstance(code_field, str) and code_field.strip():
            task_code = code_field.strip()

        raw_large_files = done_data.get("large_files")
        finished_at = _parse_iso_datetime(done_data.get("finished_at"))
        fallback_date = _date_from_run_guard_dir(run_guard_dir.name)
        record_time = finished_at or fallback_date
        if record_time is not None and record_time < cutoff:
            done_skipped_old += 1
            continue
        if record_time is None:
            if isinstance(raw_large_files, list) and raw_large_files:
                done_invalid += 1
                reason = "done_invalid_finished_at"
                invalid_done_records.append(
                    {
                        "task_code": task_code,
                        "done_record": _display_relative(done_path, norm_scratch),
                        "reason": reason,
                    }
                )
                items.append(
                    _invalid_item(
                        done_path=done_path,
                        scratch_root=norm_scratch,
                        task_code=task_code,
                        relative_path=None,
                        recorded_bytes=None,
                        reason=reason,
                    )
                )
            continue

        done_in_window += 1
        raw_small_files = done_data.get("small_files")
        if raw_small_files is None:
            small_missing += 1
        else:
            small_snapshot = _small_files_snapshot(raw_small_files)
            if small_snapshot is None:
                small_invalid += 1
            else:
                small_snapshots.append(
                    {
                        "task_code": task_code,
                        "done_record": _display_relative(done_path, norm_scratch),
                        "recorded_at": record_time.isoformat(),
                        **small_snapshot,
                    }
                )
        if raw_large_files is None:
            continue
        if not isinstance(raw_large_files, list):
            done_invalid += 1
            reason = "done_large_files_not_list"
            invalid_done_records.append(
                {
                    "task_code": task_code,
                    "done_record": _display_relative(done_path, norm_scratch),
                    "reason": reason,
                }
            )
            items.append(
                _invalid_item(
                    done_path=done_path,
                    scratch_root=norm_scratch,
                    task_code=task_code,
                    relative_path=None,
                    recorded_bytes=None,
                    reason=reason,
                )
            )
            continue

        large_files_list = cast(list[object], raw_large_files)
        clear_entries: list[dict[str, object]] = []
        for raw_entry in large_files_list:
            if not isinstance(raw_entry, dict):
                items.append(
                    _invalid_item(
                        done_path=done_path,
                        scratch_root=norm_scratch,
                        task_code=task_code,
                        relative_path=None,
                        recorded_bytes=None,
                        reason="large_file_entry_not_object",
                    )
                )
                continue
            entry = cast(dict[str, object], raw_entry)
            classification = entry.get("classification")
            if classification != TARGET_CLASSIFICATION:
                label = str(classification) if classification is not None else "MISSING"
                excluded_counts[label] += 1
                continue
            clear_entries.append(entry)

        if not clear_entries:
            continue

        owner_path = done_path.parent / "owner.json"
        owner_data, owner_error = _load_json_strict(owner_path)
        output_root: Path | None = None
        output_root_error: str | None = None
        if owner_data is None:
            output_root_error = f"owner_invalid:{owner_error}"
        else:
            output_root, root_err = _validate_output_root(
                owner_data.get("output_root_path"), norm_scratch
            )
            if root_err is not None:
                output_root_error = f"owner_{root_err}"

        for entry in clear_entries:
            raw_rel = entry.get("relative_path")
            rel_display = raw_rel if isinstance(raw_rel, str) else None
            raw_bytes = entry.get("bytes")
            recorded_bytes = (
                raw_bytes
                if isinstance(raw_bytes, int) and not isinstance(raw_bytes, bool)
                else None
            )
            if output_root is None:
                items.append(
                    _invalid_item(
                        done_path=done_path,
                        scratch_root=norm_scratch,
                        task_code=task_code,
                        relative_path=rel_display,
                        recorded_bytes=recorded_bytes,
                        reason=output_root_error or "owner_output_root_unavailable",
                    )
                )
                continue

            rel_path, rel_error = _validate_relative_path(raw_rel)
            if rel_path is None:
                items.append(
                    _invalid_item(
                        done_path=done_path,
                        scratch_root=norm_scratch,
                        task_code=task_code,
                        relative_path=rel_display,
                        recorded_bytes=recorded_bytes,
                        reason=rel_error or "invalid_relative_path",
                    )
                )
                continue

            resolved_path, resolve_error = _resolve_candidate_path(
                output_root, rel_path, norm_scratch
            )
            if resolved_path is None:
                items.append(
                    _invalid_item(
                        done_path=done_path,
                        scratch_root=norm_scratch,
                        task_code=task_code,
                        relative_path=rel_display,
                        recorded_bytes=recorded_bytes,
                        reason=resolve_error or "candidate_path_rejected",
                    )
                )
                continue

            norm_candidate = os.path.normpath(os.fspath(resolved_path))
            try:
                file_stat = os.lstat(resolved_path)
            except FileNotFoundError:
                items.append(
                    {
                        "task_code": task_code,
                        "done_record": _display_relative(done_path, norm_scratch),
                        "relative_path": rel_display,
                        "path": norm_candidate,
                        "classification": "SKIP_MISSING",
                        "reason": "file_not_found",
                        "recorded_bytes": recorded_bytes,
                        "logical_bytes": None,
                        "private_bytes": None,
                        "private_size_status": "UNKNOWN",
                        "private_size_reason": "file_not_found",
                        "msa_delete_preview": None,
                        "reminder": None,
                    }
                )
                continue
            except OSError as exc:
                items.append(
                    _invalid_item(
                        done_path=done_path,
                        scratch_root=norm_scratch,
                        task_code=task_code,
                        relative_path=rel_display,
                        recorded_bytes=recorded_bytes,
                        reason=f"lstat_error:{exc}",
                    )
                )
                continue

            if stat.S_ISLNK(file_stat.st_mode):
                items.append(
                    _invalid_item(
                        done_path=done_path,
                        scratch_root=norm_scratch,
                        task_code=task_code,
                        relative_path=rel_display,
                        recorded_bytes=recorded_bytes,
                        reason="symlink_rejected",
                    )
                )
                continue
            if not stat.S_ISREG(file_stat.st_mode):
                items.append(
                    _invalid_item(
                        done_path=done_path,
                        scratch_root=norm_scratch,
                        task_code=task_code,
                        relative_path=rel_display,
                        recorded_bytes=recorded_bytes,
                        reason="not_a_regular_file",
                    )
                )
                continue

            if norm_candidate in seen_paths:
                items.append(
                    {
                        "task_code": task_code,
                        "done_record": _display_relative(done_path, norm_scratch),
                        "relative_path": rel_display,
                        "path": norm_candidate,
                        "classification": "SKIP_DUPLICATE",
                        "reason": "duplicate_target_path",
                        "recorded_bytes": recorded_bytes,
                        "logical_bytes": file_stat.st_size,
                        "private_bytes": None,
                        "private_size_status": "UNKNOWN",
                        "private_size_reason": "skipped_duplicate",
                        "msa_delete_preview": None,
                        "reminder": None,
                    }
                )
                continue
            seen_paths.add(norm_candidate)

            private_bytes, private_status, private_reason = _measure_private_bytes(
                resolved_path, private_size_fn
            )
            clone_reason = _clone_marker_reason(resolved_path, norm_scratch, managed_clone_paths)
            if clone_reason is not None:
                items.append(
                    {
                        "task_code": task_code,
                        "done_record": _display_relative(done_path, norm_scratch),
                        "relative_path": rel_display,
                        "path": norm_candidate,
                        "classification": "CLONE_USE_GROUP_TOOL",
                        "reason": clone_reason,
                        "recorded_bytes": recorded_bytes,
                        "logical_bytes": file_stat.st_size,
                        "private_bytes": private_bytes,
                        "private_size_status": private_status,
                        "private_size_reason": private_reason,
                        "msa_delete_preview": None,
                        "reminder": CLONE_GROUP_HINT,
                    }
                )
                continue

            item: dict[str, object] = {
                "task_code": task_code,
                "done_record": _display_relative(done_path, norm_scratch),
                "relative_path": rel_display,
                "path": norm_candidate,
                "classification": "PENDING_PREVIEW",
                "reason": "awaiting_msa_delete_preview",
                "recorded_bytes": recorded_bytes,
                "logical_bytes": file_stat.st_size,
                "private_bytes": private_bytes,
                "private_size_status": private_status,
                "private_size_reason": private_reason,
                "msa_delete_preview": None,
                "reminder": None,
            }
            items.append(item)
            preview_candidates.append(item)

    candidate_paths = [str(item["path"]) for item in preview_candidates]
    preview = _run_msa_delete_preview(
        candidate_paths,
        repo_root=norm_repo,
        python_executable=active_python,
        msa_delete_script=active_msa_delete,
        preview_runner=preview_runner,
    )

    approved_paths: list[str] = []
    ambiguous_set = set(preview.ambiguous_targets)
    for item in preview_candidates:
        target = str(item["path"])
        if preview.error is not None:
            item["classification"] = "BLOCKED_BY_MSA_DELETE"
            item["reason"] = preview.error
            item["msa_delete_preview"] = {"allowed": False, "reason": preview.error}
            continue
        if target in ambiguous_set:
            reason = "preview_decision_ambiguous"
            item["classification"] = "BLOCKED_BY_MSA_DELETE"
            item["reason"] = reason
            item["msa_delete_preview"] = {"allowed": False, "reason": reason}
            continue
        decision = preview.decisions.get(target)
        if decision is None:
            reason = "preview_decision_missing"
            item["classification"] = "BLOCKED_BY_MSA_DELETE"
            item["reason"] = reason
            item["msa_delete_preview"] = {"allowed": False, "reason": reason}
            continue
        item["msa_delete_preview"] = {
            "allowed": decision.allowed,
            "reason": decision.reason,
            "logical_size_text": decision.logical_size_text,
            "private_size_text": decision.private_size_text,
            "result_confirmed": decision.result_confirmed,
        }
        if decision.allowed:
            item["classification"] = "ALLOW"
            item["reason"] = decision.reason or "msa_delete_preview_allowed"
            approved_paths.append(target)
        else:
            item["classification"] = "BLOCKED_BY_MSA_DELETE"
            item["reason"] = decision.reason or "msa_delete_preview_blocked"

    items.sort(
        key=lambda item: (
            str(item.get("classification", "")),
            str(item.get("task_code", "")),
            str(item.get("relative_path") or ""),
        )
    )
    allowed_items = [item for item in items if item["classification"] == "ALLOW"]
    blocked_items = [item for item in items if item["classification"] == "BLOCKED_BY_MSA_DELETE"]
    clone_items = [item for item in items if item["classification"] == "CLONE_USE_GROUP_TOOL"]
    missing_items = [item for item in items if item["classification"] == "SKIP_MISSING"]
    invalid_items = [item for item in items if item["classification"] == "SKIP_INVALID"]
    duplicate_items = [item for item in items if item["classification"] == "SKIP_DUPLICATE"]
    existing_items = [*allowed_items, *blocked_items, *clone_items]

    owner_delete_list_path = norm_output_dir / "owner-delete.txt"
    owner_command_path = norm_output_dir / "owner-command.txt"
    plan_json_path = norm_output_dir / "plan.json"

    owner_delete_content = "\n".join(approved_paths) + "\n" if approved_paths else ""
    owner_command: str | None = (
        build_owner_command(
            python_executable=active_python,
            msa_delete_script=active_msa_delete,
            owner_delete_list=owner_delete_list_path,
        )
        if approved_paths
        else None
    )
    owner_command_content = f"{owner_command}\n" if owner_command is not None else ""

    allowed_rollup = _size_rollup(allowed_items)
    clone_rollup = _size_rollup(clone_items)
    all_existing_rollup = _size_rollup(existing_items)

    plan: dict[str, object] = {
        "schema_version": SCHEMA_VERSION,
        "generated_at": current_time.isoformat(),
        "repo_root": os.fspath(norm_repo),
        "scratch_root": os.fspath(norm_scratch),
        "days": days,
        "cutoff_at": cutoff.isoformat(),
        "estimate_disclaimer": ESTIMATE_DISCLAIMER,
        "summary": {
            "done_files_scanned": len(done_entries),
            "done_files_in_window": done_in_window,
            "done_files_skipped_old": done_skipped_old,
            "done_files_invalid": done_invalid,
            "excluded_by_classification": dict(sorted(excluded_counts.items())),
            "clear_candidate_total": len(items),
            "allowed_count": len(allowed_items),
            "blocked_by_msa_delete_count": len(blocked_items),
            "clone_use_group_tool_count": len(clone_items),
            "skip_missing_count": len(missing_items),
            "skip_invalid_count": len(invalid_items),
            "skip_duplicate_count": len(duplicate_items),
            "allowed_sizes": allowed_rollup,
            "clone_sizes": clone_rollup,
            "all_existing_sizes": all_existing_rollup,
        },
        "msa_delete_preview": {
            "invoked": preview.invoked,
            "command": preview.command,
            "returncode": preview.returncode,
            "summary_line": preview.summary_line,
            "stderr": preview.stderr,
            "error": preview.error,
            "candidate_count": len(candidate_paths),
            "allowed_count": len(allowed_items),
            "blocked_count": len(blocked_items),
            "ambiguous_targets": list(preview.ambiguous_targets),
        },
        "owner_delete_list_path": os.fspath(owner_delete_list_path),
        "owner_command_path": os.fspath(owner_command_path),
        "owner_command": owner_command,
        "items": items,
        "invalid_done_records": invalid_done_records,
        "small_file_snapshots": {
            "records": small_snapshots,
            "missing_count": small_missing,
            "invalid_count": small_invalid,
            "disclaimer": (
                "Historic logical sizes can be stale, overlap, or share blocks; "
                "they are not current or reclaimable space."
            ),
        },
    }
    canonical_plan = cast(dict[str, object], json.loads(json.dumps(plan, ensure_ascii=False)))

    _atomic_write_text(owner_delete_list_path, owner_delete_content)
    _atomic_write_text(owner_command_path, owner_command_content)
    _atomic_write_text(
        plan_json_path,
        json.dumps(canonical_plan, ensure_ascii=False, indent=2) + "\n",
    )
    return canonical_plan


def _default_python(repo_root: Path) -> Path:
    venv_python = repo_root / ".venv" / "bin" / "python"
    if venv_python.exists():
        return venv_python
    return Path(sys.executable)


def _format_text_report(plan: dict[str, object]) -> str:
    summary = cast(dict[str, object], plan["summary"])
    allowed_sizes = cast(dict[str, object], summary["allowed_sizes"])
    clone_sizes = cast(dict[str, object], summary["clone_sizes"])
    allowed_private_display = allowed_sizes["private_bytes_display"]
    clone_private_display = clone_sizes["private_bytes_display"]
    lines = [
        (
            f"DONE 殘留掃描（近 {plan['days']} 天）："
            f"CLEAR_CANDIDATE 共 {summary['clear_candidate_total']} 筆"
        ),
        (
            f"- 通過 msa_delete 預覽可刪（ALLOW）：{summary['allowed_count']} 筆"
            f"（邏輯 {allowed_sizes['logical_display']}，估私有 {allowed_private_display}）"
        ),
        (
            "- msa_delete 預覽擋下（BLOCKED_BY_MSA_DELETE）："
            f"{summary['blocked_by_msa_delete_count']} 筆"
        ),
        (
            f"- 受管 APFS 複本（CLONE_USE_GROUP_TOOL）：{summary['clone_use_group_tool_count']} 筆"
            f"（邏輯 {clone_sizes['logical_display']}，估私有 {clone_private_display}）"
        ),
        f"- 已不存在（SKIP_MISSING）：{summary['skip_missing_count']} 筆",
        f"- 無效或拒收（SKIP_INVALID）：{summary['skip_invalid_count']} 筆",
        f"- 重複路徑（SKIP_DUPLICATE）：{summary['skip_duplicate_count']} 筆",
        f"注意：{plan['estimate_disclaimer']}",
        f"清單：{plan['owner_delete_list_path']}",
    ]
    owner_command = plan.get("owner_command")
    if isinstance(owner_command, str) and owner_command:
        lines.append(f"Owner 指令：{owner_command}")
    else:
        lines.append("Owner 指令：（0 筆可刪，未產生執行指令）")
    snapshots = cast(dict[str, object], plan["small_file_snapshots"])
    records = cast(list[dict[str, object]], snapshots["records"])
    visible = sorted(records, key=lambda item: -cast(int, item["logical_bytes"]))[:20]
    lines.append(
        f"小檔結案紀錄：{len(records)} 筆，未提供 {snapshots['missing_count']} 筆，"
        f"格式無效 {snapshots['invalid_count']} 筆；最多顯示 20 筆。"
    )
    lines.append("下列為結案時邏輯大小，可能過期、重疊或共用區塊，不代表可回收空間。")
    for record in visible:
        lines.append(
            f"- 任務 {json.dumps(record['task_code'], ensure_ascii=False)} "
            f"時間 {record['recorded_at']}：{record['file_count']} 檔，"
            f"邏輯 {_format_bytes(cast(int, record['logical_bytes']))}"
        )
        groups = cast(list[dict[str, object]], record["groups"])
        for group in groups[:3]:
            lines.append(
                f"  {json.dumps(group['directory'], ensure_ascii=False)} "
                f"{group['classification']}：{group['files']} 檔，"
                f"邏輯 {_format_bytes(cast(int, group['logical_bytes']))}"
            )
    return "\n".join(lines) + "\n"


def main(argv: Sequence[str] | None = None) -> int:
    default_repo = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(
        description=(
            "彙整 DONE 紀錄中的 CLEAR_CANDIDATE 殘留大檔，"
            "經 msa_delete 唯讀預覽驗證後輸出刪除清單。"
        ),
        allow_abbrev=False,
    )
    parser.add_argument(
        "--days",
        type=_positive_int,
        default=DEFAULT_DAYS,
        help=f"只掃描最近 N 天內完成的 DONE 紀錄（預設 {DEFAULT_DAYS}）",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        required=True,
        help="輸出 plan.json、owner-delete.txt、owner-command.txt 的資料夾",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=default_repo,
        help="主 checkout 根目錄（預設為此腳本所屬專案根目錄）",
    )
    parser.add_argument(
        "--scratch-root",
        type=Path,
        default=None,
        help="共用 _scratch 目錄（預設 <repo-root>/.task-data/_scratch）",
    )
    parser.add_argument(
        "--clone-list",
        type=Path,
        action="append",
        default=[],
        help="可重複指定的受管 APFS 複本清單（每行一個絕對路徑）",
    )
    parser.add_argument(
        "--python",
        type=Path,
        default=None,
        help="呼叫 msa_delete.py 與寫入 owner-command.txt 使用的 Python 路徑",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="以 JSON 輸出 plan 內容",
    )
    args = parser.parse_args(argv)
    repo_root: Path = args.repo_root
    scratch_root: Path = args.scratch_root or (repo_root / ".task-data" / "_scratch")
    plan = build_plan(
        repo_root=repo_root,
        scratch_root=scratch_root,
        output_dir=args.output_dir,
        days=args.days,
        clone_list_paths=list(args.clone_list),
        python_executable=args.python,
    )
    if args.json:
        sys.stdout.write(json.dumps(plan, ensure_ascii=False, indent=2) + "\n")
    else:
        sys.stdout.write(_format_text_report(plan))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
