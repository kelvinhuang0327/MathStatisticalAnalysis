"""Safely preview or expire stale focused-pytest temporary directories."""

# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import errno
import os
import pwd
import random
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

_NAME_PREFIX = "msa-pytest."
_NAME_RE = re.compile(r"^msa-pytest\.[A-Za-z0-9]{6}$")
_DEFAULT_BUDGET_SECONDS = 5.0
_MAX_AGE_SECONDS = 24 * 60 * 60


@dataclass(frozen=True)
class ProcessUsage:
    open_paths: tuple[str, ...] | None
    command_lines: tuple[str, ...] | None
    error: str | None = None


@dataclass(frozen=True)
class Candidate:
    path: Path
    size_bytes: int | None
    last_modified: float | None
    will_remove: bool
    reason: str


@dataclass(frozen=True)
class CleanupResult:
    candidates: tuple[Candidate, ...]
    removed: tuple[Path, ...]
    elapsed_seconds: float
    timed_out: bool
    error: str | None = None


@dataclass(frozen=True)
class TreeScan:
    size_bytes: int
    last_modified: float | None
    has_files: bool
    has_worktree: bool
    has_merge_pending: bool
    error: str | None = None


def _remaining(deadline: float | None) -> float | None:
    if deadline is None:
        return None
    return max(0.0, deadline - time.monotonic())


def _run_checked(command: Sequence[str], timeout: float) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        list(command),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
        timeout=max(0.01, timeout),
    )


def _probe_process_usage(root: Path, deadline: float | None) -> ProcessUsage:
    lsof = shutil.which("lsof")
    if lsof is None:
        return ProcessUsage(None, None, "找不到 lsof，無法確認是否有程序開啟檔案。")
    ps = shutil.which("ps")
    if ps is None:
        return ProcessUsage(None, None, "找不到 ps，無法確認程序指令列。")

    try:
        timeout = _remaining(deadline)
        if timeout is not None and timeout <= 0:
            return ProcessUsage(None, None, "已達清理時間上限，無法完成程序檢查。")
        open_result = _run_checked(
            [lsof, "-nP", "-F0n", "-u", str(os.getuid())],
            _DEFAULT_BUDGET_SECONDS if timeout is None else timeout,
        )
        if (
            open_result.returncode not in {0, 1}
            or open_result.stderr.strip()
            or (open_result.returncode == 1 and open_result.stdout.strip())
        ):
            detail = open_result.stderr.strip() or f"lsof 結束碼 {open_result.returncode}。"
            return ProcessUsage(None, None, f"lsof 無法完整檢查：{detail}")

        timeout = _remaining(deadline)
        if timeout is not None and timeout <= 0:
            return ProcessUsage(None, None, "已達清理時間上限，無法完成程序檢查。")
        process_result = _run_checked(
            [ps, "-U", pwd.getpwuid(os.getuid()).pw_name, "-o", "command="],
            _DEFAULT_BUDGET_SECONDS if timeout is None else timeout,
        )
        if process_result.returncode != 0 or process_result.stderr.strip():
            detail = process_result.stderr.strip() or f"ps 結束碼 {process_result.returncode}。"
            return ProcessUsage(None, None, f"ps 無法完整檢查：{detail}")
    except (OSError, subprocess.TimeoutExpired) as exc:
        return ProcessUsage(None, None, f"程序檢查失敗：{exc}")

    root_key = str(root).casefold().rstrip(os.sep)
    root_prefix = f"{root_key}{os.sep}"
    open_paths = tuple(
        name
        for field in open_result.stdout.split("\0")
        if field.startswith("n") and len(field) > 1
        if (name := field[1:]).casefold() == root_key
        or name.casefold().startswith(root_prefix)
    )
    command_lines = tuple(line for line in process_result.stdout.splitlines() if line.strip())
    return ProcessUsage(open_paths, command_lines)


def _candidate_paths(root: Path, deadline: float | None) -> tuple[list[Path], bool]:
    paths: list[Path] = []
    timed_out = False
    try:
        with os.scandir(root) as entries:
            for entry in entries:
                if deadline is not None and time.monotonic() >= deadline:
                    timed_out = True
                    break
                if entry.name.startswith(_NAME_PREFIX):
                    paths.append(Path(entry.path))
    except OSError:
        raise
    return sorted(paths), timed_out


def _scan_contents(path: Path, deadline: float | None) -> TreeScan:
    """Return size, newest non-directory mtime, worktree/marker, or scan error."""
    total_size = 0
    newest_file_mtime: float | None = None
    has_worktree = False
    has_merge_pending = False
    has_files = False
    pending = [path]

    while pending:
        if deadline is not None and time.monotonic() >= deadline:
            return TreeScan(
                total_size,
                newest_file_mtime,
                has_files,
                has_worktree,
                has_merge_pending,
                "已達清理時間上限，掃描未完成。",
            )
        current = pending.pop()
        try:
            with os.scandir(current) as entries:
                for entry in entries:
                    if deadline is not None and time.monotonic() >= deadline:
                        return TreeScan(
                            total_size,
                            newest_file_mtime,
                            has_files,
                            has_worktree,
                            has_merge_pending,
                            "已達清理時間上限，掃描未完成。",
                        )
                    try:
                        entry_stat = entry.stat(follow_symlinks=False)
                    except OSError as exc:
                        return TreeScan(
                            total_size,
                            newest_file_mtime,
                            has_files,
                            has_worktree,
                            has_merge_pending,
                            str(exc),
                        )
                    if entry.name == ".git":
                        has_worktree = True
                    if entry.name == "MERGE_PENDING.json":
                        has_merge_pending = True
                    if stat.S_ISDIR(entry_stat.st_mode):
                        pending.append(Path(entry.path))
                    else:
                        has_files = True
                        total_size += entry_stat.st_size
                        if newest_file_mtime is None or entry_stat.st_mtime > newest_file_mtime:
                            newest_file_mtime = entry_stat.st_mtime
        except OSError as exc:
            return TreeScan(
                total_size,
                newest_file_mtime,
                has_files,
                has_worktree,
                has_merge_pending,
                str(exc),
            )

    return TreeScan(
        total_size,
        newest_file_mtime,
        has_files,
        has_worktree,
        has_merge_pending,
    )


def _path_is_open(path: Path, open_paths: tuple[str, ...]) -> bool:
    path_key = str(path).casefold()
    prefix = f"{path_key}{os.sep}"
    return any(
        open_path.casefold() == path_key or open_path.casefold().startswith(prefix)
        for open_path in open_paths
    )


def _assess_candidate(
    path: Path,
    usage: ProcessUsage,
    *,
    now: float,
    deadline: float | None,
) -> Candidate:
    try:
        info = path.lstat()
    except OSError as exc:
        return Candidate(path, None, None, False, f"無法讀取資料夾狀態：{exc}")

    if _NAME_RE.fullmatch(path.name) is None:
        return Candidate(
            path,
            info.st_size,
            info.st_mtime,
            False,
            "名稱不符合 msa-pytest. 加 6 個英數字。",
        )
    if stat.S_ISLNK(info.st_mode):
        return Candidate(path, info.st_size, info.st_mtime, False, "目標是符號連結。")
    if not stat.S_ISDIR(info.st_mode):
        return Candidate(path, info.st_size, info.st_mtime, False, "目標不是一般資料夾。")
    if info.st_uid != os.getuid():
        return Candidate(path, info.st_size, info.st_mtime, False, "擁有者不是目前使用者。")

    scan = _scan_contents(path, deadline)
    size_bytes = scan.size_bytes
    newest_mtime = scan.last_modified
    if scan.has_merge_pending:
        return Candidate(
            path, size_bytes, newest_mtime, False, "含 MERGE_PENDING.json 待匯入標記。"
        )
    if scan.has_worktree:
        return Candidate(path, size_bytes, newest_mtime, False, "含 Git 工作樹標記 .git。")
    if scan.error is not None:
        return Candidate(path, size_bytes, newest_mtime, False, scan.error)
    if usage.error is not None or usage.open_paths is None or usage.command_lines is None:
        detail = usage.error or "程序狀態無法判斷。"
        return Candidate(path, size_bytes, newest_mtime, False, detail)
    if _path_is_open(path, usage.open_paths):
        return Candidate(path, size_bytes, newest_mtime, False, "lsof 發現資料夾內有開啟中的檔案。")
    if any(path.name.casefold() in line.casefold() for line in usage.command_lines):
        return Candidate(path, size_bytes, newest_mtime, False, "程序指令列使用了這個資料夾。")

    if not scan.has_files:
        return Candidate(path, size_bytes, None, True, "空資料夾，未留下測試檔案。")
    if newest_mtime is None:
        return Candidate(path, size_bytes, None, False, "無法判定檔案最後修改時間。")
    age_seconds = now - newest_mtime
    if age_seconds <= _MAX_AGE_SECONDS:
        return Candidate(path, size_bytes, newest_mtime, False, "有檔案在最近 24 小時內修改。")
    return Candidate(path, size_bytes, newest_mtime, True, "所有檔案超過 24 小時未修改。")


def _remove_tree_until(path: Path, deadline: float) -> tuple[bool, str | None]:
    """Remove a checked tree without following symlinks or starting work past deadline."""
    pending: list[tuple[Path, bool]] = [(path, False)]
    while pending:
        if time.monotonic() >= deadline:
            return False, "已達 5 秒清理上限，剩餘項目留待下次清理。"
        current, remove_directory = pending.pop()
        try:
            info = current.lstat()
            is_directory = stat.S_ISDIR(info.st_mode) and not stat.S_ISLNK(info.st_mode)
            if current == path and not is_directory:
                return False, "刪除前目標已不再是一般資料夾，停止處理。"
            if remove_directory:
                if is_directory:
                    current.rmdir()
                else:
                    current.unlink()
                continue
            if not is_directory:
                current.unlink()
                continue
            pending.append((current, True))
            children: list[Path] = []
            with os.scandir(current) as entries:
                for entry in entries:
                    if time.monotonic() >= deadline:
                        return False, "已達 5 秒清理上限，剩餘項目留待下次清理。"
                    children.append(Path(entry.path))
            for child in reversed(children):
                pending.append((child, False))
        except OSError as exc:
            return False, f"移除失敗：{exc}"
    return True, None


def _mark_pending_for_next_run(
    candidates: list[Candidate], indices: Sequence[int]
) -> None:
    for index in indices:
        candidate = candidates[index]
        if candidate.will_remove:
            candidates[index] = Candidate(
                candidate.path,
                candidate.size_bytes,
                candidate.last_modified,
                False,
                "已達清理時間上限，留待下次檢查。",
            )


def inspect_temp_folders(
    root: Path,
    *,
    preview: bool,
    budget_seconds: float | None = _DEFAULT_BUDGET_SECONDS,
    now: float | None = None,
) -> CleanupResult:
    """Inspect direct children; cleanup mode is bounded and fails closed."""
    started = time.monotonic()
    deadline = None if budget_seconds is None else started + max(0.01, budget_seconds)
    try:
        root_info = root.lstat()
        if stat.S_ISLNK(root_info.st_mode) or not stat.S_ISDIR(root_info.st_mode):
            raise OSError("暫存根目錄不是一般資料夾。")
        if root.resolve(strict=True) != root:
            raise OSError("暫存根目錄不是 canonical realpath。")
        paths, enumeration_timed_out = _candidate_paths(root, deadline)
    except OSError as exc:
        return CleanupResult((), (), time.monotonic() - started, False, str(exc))

    current_time = time.time() if now is None else now
    candidates: list[Candidate] = []
    timed_out = enumeration_timed_out

    if preview:
        no_process_usage = ProcessUsage((), ())
        for index, path in enumerate(paths):
            if deadline is not None and time.monotonic() >= deadline:
                timed_out = True
                candidates.extend(
                    Candidate(
                        remaining,
                        None,
                        None,
                        False,
                        "已達清理時間上限，留待下次檢查。",
                    )
                    for remaining in paths[index:]
                )
                break
            candidates.append(
                _assess_candidate(
                    path, no_process_usage, now=current_time, deadline=deadline
                )
            )

        if any(candidate.will_remove for candidate in candidates):
            usage = _probe_process_usage(root, deadline)
            for index, candidate in enumerate(candidates):
                if not candidate.will_remove:
                    continue
                reason = _process_block_reason(candidate.path, usage)
                if reason is not None:
                    candidates[index] = Candidate(
                        candidate.path,
                        candidate.size_bytes,
                        candidate.last_modified,
                        False,
                        reason,
                    )

        return CleanupResult(
            tuple(candidates), (), time.monotonic() - started, timed_out
        )

    # For cleanup, defer walking candidate contents until after process checks.
    # An empty directory can be safely identified and removed by one atomic rmdir.
    eligible_indices: list[int] = []
    for index, path in enumerate(paths):
        if deadline is not None and time.monotonic() >= deadline:
            timed_out = True
            candidates.extend(
                Candidate(
                    remaining,
                    None,
                    None,
                    False,
                    "已達清理時間上限，留待下次檢查。",
                )
                for remaining in paths[index:]
            )
            break
        try:
            info = path.lstat()
        except OSError as exc:
            candidates.append(
                Candidate(path, None, None, False, f"無法讀取資料夾狀態：{exc}")
            )
            continue
        if _NAME_RE.fullmatch(path.name) is None:
            candidates.append(
                Candidate(
                    path,
                    info.st_size,
                    info.st_mtime,
                    False,
                    "名稱不符合 msa-pytest. 加 6 個英數字。",
                )
            )
        elif stat.S_ISLNK(info.st_mode):
            candidates.append(
                Candidate(path, info.st_size, info.st_mtime, False, "目標是符號連結。")
            )
        elif not stat.S_ISDIR(info.st_mode):
            candidates.append(
                Candidate(path, info.st_size, info.st_mtime, False, "目標不是一般資料夾。")
            )
        elif info.st_uid != os.getuid():
            candidates.append(
                Candidate(path, info.st_size, info.st_mtime, False, "擁有者不是目前使用者。")
            )
        else:
            eligible_indices.append(len(candidates))
            candidates.append(Candidate(path, 0, None, True, "待檢查。"))

    usage = _probe_process_usage(root, deadline) if eligible_indices else ProcessUsage((), ())
    removed: list[Path] = []
    nonempty_indices: list[int] = []
    for eligible_position, index in enumerate(eligible_indices):
        if deadline is not None and time.monotonic() >= deadline:
            timed_out = True
            _mark_pending_for_next_run(
                candidates,
                [*nonempty_indices, *eligible_indices[eligible_position:]],
            )
            break
        candidate = candidates[index]
        reason = _process_block_reason(candidate.path, usage)
        if reason is not None:
            candidates[index] = Candidate(
                candidate.path,
                candidate.size_bytes,
                candidate.last_modified,
                False,
                reason,
            )
            continue
        try:
            current_info = candidate.path.lstat()
        except OSError as exc:
            candidates[index] = Candidate(
                candidate.path,
                candidate.size_bytes,
                candidate.last_modified,
                False,
                f"刪除前無法重新確認資料夾：{exc}",
            )
            continue
        if stat.S_ISLNK(current_info.st_mode):
            candidates[index] = Candidate(
                candidate.path,
                candidate.size_bytes,
                candidate.last_modified,
                False,
                "刪除前目標已變成符號連結。",
            )
            continue
        if not stat.S_ISDIR(current_info.st_mode):
            candidates[index] = Candidate(
                candidate.path,
                candidate.size_bytes,
                candidate.last_modified,
                False,
                "刪除前目標已不再是一般資料夾。",
            )
            continue
        if current_info.st_uid != os.getuid():
            candidates[index] = Candidate(
                candidate.path,
                candidate.size_bytes,
                candidate.last_modified,
                False,
                "刪除前擁有者已不是目前使用者。",
            )
            continue
        try:
            candidate.path.rmdir()
        except OSError as exc:
            if exc.errno in {errno.ENOTEMPTY, errno.EEXIST}:
                nonempty_indices.append(index)
            else:
                candidates[index] = Candidate(
                    candidate.path,
                    candidate.size_bytes,
                    candidate.last_modified,
                    False,
                    f"移除空資料夾失敗：{exc}",
                )
        else:
            removed.append(candidate.path)
            candidates[index] = Candidate(
                candidate.path, 0, None, True, "空資料夾，未留下測試檔案。"
            )

    random.shuffle(nonempty_indices)
    for position, index in enumerate(nonempty_indices):
        if deadline is not None and time.monotonic() >= deadline:
            timed_out = True
            _mark_pending_for_next_run(candidates, nonempty_indices[position:])
            break
        candidate = _assess_candidate(
            candidates[index].path, usage, now=current_time, deadline=deadline
        )
        candidates[index] = candidate
        if not candidate.will_remove:
            if "時間上限" in candidate.reason:
                timed_out = True
                _mark_pending_for_next_run(candidates, nonempty_indices[position + 1 :])
                break
            continue
        removal_deadline = (
            time.monotonic() + _DEFAULT_BUDGET_SECONDS
            if deadline is None
            else deadline
        )
        succeeded, error = _remove_tree_until(candidate.path, removal_deadline)
        if succeeded:
            removed.append(candidate.path)
        else:
            timed_out = timed_out or "時間上限" in (error or "")
            candidates[index] = Candidate(
                candidate.path,
                candidate.size_bytes,
                candidate.last_modified,
                False,
                error or "移除失敗。",
            )
            if timed_out:
                _mark_pending_for_next_run(candidates, nonempty_indices[position + 1 :])
                break

    return CleanupResult(
        tuple(candidates), tuple(removed), time.monotonic() - started, timed_out
    )


def _process_block_reason(path: Path, usage: ProcessUsage) -> str | None:
    if usage.error is not None or usage.open_paths is None or usage.command_lines is None:
        return usage.error or "程序狀態無法判斷。"
    if _path_is_open(path, usage.open_paths):
        return "lsof 發現資料夾內有開啟中的檔案。"
    if any(path.name.casefold() in line.casefold() for line in usage.command_lines):
        return "程序指令列使用了這個資料夾。"
    return None


def _format_size(size_bytes: int | None) -> str:
    if size_bytes is None:
        return "未知"
    if size_bytes >= 1024**3:
        return f"{size_bytes / 1024**3:.2f} GiB"
    if size_bytes >= 1024**2:
        return f"{size_bytes / 1024**2:.2f} MiB"
    if size_bytes >= 1024:
        return f"{size_bytes / 1024:.1f} KiB"
    return f"{size_bytes} B"


def _format_time(timestamp: float | None) -> str:
    if timestamp is None:
        return "無檔案"
    return datetime.fromtimestamp(timestamp, tz=UTC).isoformat(timespec="seconds")


def _print_result(
    result: CleanupResult, *, preview: bool, root: Path, quiet: bool = False
) -> None:
    action = "PREVIEW" if preview else "CLEANUP"
    print(f"{action} root={root}")
    if not quiet:
        print("資料夾\t大小\t最後修改（UTC）\t會清理\t原因")
        for candidate in result.candidates:
            print(
                f"{candidate.path}\t{_format_size(candidate.size_bytes)}\t"
                f"{_format_time(candidate.last_modified)}\t"
                f"{'是' if candidate.will_remove else '否'}\t{candidate.reason}"
            )
    eligible = [candidate for candidate in result.candidates if candidate.will_remove]
    eligible_bytes = sum(candidate.size_bytes or 0 for candidate in eligible)
    removed_bytes = sum(
        candidate.size_bytes or 0
        for candidate in result.candidates
        if candidate.path in result.removed
    )
    print(
        "總數={total} 可清={eligible} 可清大小={size} 已清={removed} "
        "已清大小={removed_size} 耗時={elapsed:.3f}s 超時={timed_out}".format(
            total=len(result.candidates),
            eligible=len(eligible),
            size=_format_size(eligible_bytes),
            removed=len(result.removed),
            removed_size=_format_size(removed_bytes),
            elapsed=result.elapsed_seconds,
            timed_out="是" if result.timed_out else "否",
        )
    )
    if result.error:
        print(f"無法清理：{result.error}")


def cleanup_temp_folders(
    root: Path, *, budget_seconds: float = 4.5
) -> CleanupResult:
    """Best-effort cleanup for an already-running focused-pytest process."""
    try:
        result = inspect_temp_folders(
            root,
            preview=False,
            budget_seconds=min(_DEFAULT_BUDGET_SECONDS, max(0.01, budget_seconds)),
        )
        _print_result(result, preview=False, root=root, quiet=True)
        if result.error:
            print(f"WARNING: 聚焦測試暫存清理略過：{result.error}", file=sys.stderr)
        return result
    except (Exception, KeyboardInterrupt) as exc:  # cleanup errors must not change test status
        print(f"WARNING: 聚焦測試暫存清理失敗，測試繼續：{exc}", file=sys.stderr)
        return CleanupResult((), (), 0.0, False, str(exc))


def _expected_cleanup_root() -> Path:
    configured = os.environ.get("TMPDIR")
    path = Path(configured) if configured else Path(tempfile.gettempdir())
    return path.resolve(strict=True)


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--preview", action="store_true", help="唯讀預覽候選資料夾")
    mode.add_argument("--cleanup", action="store_true", help="清理符合條件的過期資料夾")
    parser.add_argument("--tmp-root", type=Path, help="暫存根目錄；預設使用目前的 TMPDIR")
    parser.add_argument(
        "--budget-seconds",
        type=float,
        default=_DEFAULT_BUDGET_SECONDS,
        help="清理時間上限，最高為 5 秒",
    )
    parser.add_argument("--quiet", action="store_true", help="只輸出清理摘要")
    arguments = parser.parse_args(argv)
    preview = not arguments.cleanup
    try:
        root = arguments.tmp_root or _expected_cleanup_root()
        root = root.resolve(strict=True)
        if not preview and root != _expected_cleanup_root():
            print("清理根目錄必須與目前 TMPDIR 相同；保留所有候選資料夾。", file=sys.stderr)
            return 0
        budget = (
            None
            if preview
            else min(_DEFAULT_BUDGET_SECONDS, max(0.01, arguments.budget_seconds))
        )
        if not preview:
            cleanup_temp_folders(root, budget_seconds=budget or _DEFAULT_BUDGET_SECONDS)
            return 0
        result = inspect_temp_folders(root, preview=preview, budget_seconds=budget)
        _print_result(result, preview=preview, root=root, quiet=arguments.quiet)
        return 1 if result.error else 0
    except Exception as exc:  # cleanup errors must not change the focused-test exit code
        if arguments.cleanup:
            print(f"WARNING: 聚焦測試暫存清理失敗，測試繼續：{exc}", file=sys.stderr)
            return 0
        print(f"預覽失敗：{exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
