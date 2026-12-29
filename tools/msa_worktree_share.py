"""Share unchanged tracked files in idle worktrees with the main checkout.

The preview is read-only. Execution replaces only byte-identical, clean,
tracked regular files with APFS clones of the corresponding main checkout file.
"""

# Traditional Chinese CLI messages intentionally use full-width punctuation.
# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import hashlib
import os
import stat
import subprocess
import sys
import tempfile
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path

if __package__:
    from . import msa_delete, msa_worktree_new
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools import msa_delete, msa_worktree_new

MAIN_CHECKOUT = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
TOOL_REPO = Path(__file__).resolve().parents[1]
TEMP_PREFIX = ".msa-worktree-share-"
Command = Callable[..., subprocess.CompletedProcess[bytes]]


@dataclass(frozen=True)
class Candidate:
    path: Path
    main_path: Path
    mode: int
    mtime_ns: int
    size: int
    sha256: str


@dataclass
class WorktreePreview:
    path: Path
    candidates: list[Candidate]
    skipped_files: int
    reason: str | None
    estimate_bytes: int
    status: bytes | None


def _run(argv: list[str], *, cwd: Path) -> subprocess.CompletedProcess[bytes]:
    if argv and argv[0] == "git":
        argv = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *argv[1:]]
    return subprocess.run(argv, cwd=cwd, capture_output=True, timeout=60, check=False)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _git(repo: Path, *args: str) -> bytes:
    result = _run(["git", "-C", str(repo), *args], cwd=repo)
    if result.returncode:
        raise OSError(result.stderr.decode(errors="replace").strip() or "git command failed")
    return result.stdout


def _tracked_and_dirty(repo: Path) -> tuple[list[bytes], set[bytes]]:
    tracked = _git(repo, "ls-files", "-z").split(b"\0")
    tracked = [item for item in tracked if item]
    raw_status = _git(repo, "status", "--porcelain=v1", "-z", "--untracked-files=all")
    dirty: set[bytes] = set()
    chunks = raw_status.split(b"\0")
    index = 0
    while index < len(chunks) and chunks[index]:
        entry = chunks[index]
        if len(entry) < 4:
            raise OSError("unparseable git status output")
        dirty.add(entry[3:])
        if entry[:2].find(b"R") >= 0 or entry[:2].find(b"C") >= 0:
            index += 1
        index += 1
    return tracked, dirty


def _open_file_paths(root: Path) -> tuple[set[Path], str | None]:
    result = subprocess.run(
        ["lsof", "-nP", "-Fpn", "+D", str(root)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    if result.returncode not in (0, 1) or result.stderr.strip():
        return set(), result.stderr.strip() or f"lsof exit {result.returncode}"
    opened: set[Path] = set()
    for line in result.stdout.splitlines():
        if line.startswith("n"):
            try:
                opened.add(Path(line[1:]).resolve(strict=False))
            except OSError:
                return set(), "could not resolve lsof path"
    return opened, None


def _protected_path(path: Path) -> bool:
    raw = str(path)
    home = str(Path.home())
    forbidden = (
        "/data/",
        "/.task-data/",
        "/Library/Application Support/LottoLab/",
        "B649_PRODUCTION_56c9715c",
        "_OPERATIONAL_PREDICTION_LOOP_R1/",
    )
    return (
        any(part in raw for part in forbidden)
        or raw.startswith(home + "/Library/Application Support/LottoLab/")
        or path.name.casefold().startswith("b649_production_")
    )


def _tree_reason(
    path: Path,
    manager: msa_delete.DeleteManager,
    protections: msa_delete.ProtectionSnapshot,
) -> str | None:
    if _protected_path(path):
        return "AGENTS.md 保護路徑"
    protected = msa_delete.protected_overlap(path, protections)
    if protected is not None:
        return "既有刪除工具保護：" + protected.source
    processes = manager._processes_using_worktree(path)  # pyright: ignore[reportPrivateUsage]
    if processes:
        return "程序正在使用工作樹"
    recent = msa_delete.assess_recent_use(manager, str(path))
    if recent.error:
        return "無法確認近期使用：" + recent.error
    if recent.recent:
        return "近期使用：" + recent.reason
    git_dir = Path(
        os.fsdecode(_git(path, "rev-parse", "--path-format=absolute", "--git-dir")).strip()
    )
    if any(
        (git_dir / item).exists()
        for item in (
            "MERGE_HEAD",
            "REBASE_HEAD",
            "rebase-merge",
            "rebase-apply",
            "CHERRY_PICK_HEAD",
        )
    ):
        return "正在合併、變基或 cherry-pick"
    return None


def _candidate_for(
    root: Path, relative: bytes, dirty: set[bytes], opened: set[Path]
) -> Candidate | None:
    if relative in dirty:
        return None
    rel = Path(os.fsdecode(relative))
    destination = root / rel
    source = MAIN_CHECKOUT / rel
    try:
        destination_stat = destination.lstat()
        source_stat = source.lstat()
        if not stat.S_ISREG(destination_stat.st_mode) or not stat.S_ISREG(source_stat.st_mode):
            return None
        if destination.resolve(strict=False) in opened:
            return None
        if destination_stat.st_size != source_stat.st_size or _sha256(destination) != _sha256(
            source
        ):
            return None
        return Candidate(
            destination,
            source,
            stat.S_IMODE(destination_stat.st_mode),
            destination_stat.st_mtime_ns,
            destination_stat.st_size,
            _sha256(destination),
        )
    except OSError:
        return None


def _preview_tree(
    path: Path,
    manager: msa_delete.DeleteManager,
    protections: msa_delete.ProtectionSnapshot,
) -> WorktreePreview:
    status_before: bytes | None = None
    try:
        if not path.is_dir():
            return WorktreePreview(path, [], 0, "工作樹路徑不存在", 0, None)
        status_before = _git(path, "status", "--porcelain=v1", "-z", "--untracked-files=all")
        reason = _tree_reason(path, manager, protections)
        if reason:
            return WorktreePreview(path, [], 0, reason, 0, status_before)
        tracked, dirty = _tracked_and_dirty(path)
        opened, error = _open_file_paths(path)
        if error:
            return WorktreePreview(
                path, [], len(tracked), "無法確認開啟中的檔案：" + error, 0, status_before
            )
        candidates = [
            candidate
            for rel in tracked
            if (candidate := _candidate_for(path, rel, dirty, opened)) is not None
        ]
        private = msa_delete.measure_private_size(path)
        if private.files is None:
            return WorktreePreview(
                path,
                [],
                len(tracked),
                "無法量測私有大小：" + (private.reason or "未知錯誤"),
                0,
                status_before,
            )
        estimate = 0
        seen_inodes: set[tuple[int, int]] = set()
        for candidate in candidates:
            info = candidate.path.lstat()
            inode = (info.st_dev, info.st_ino)
            if inode not in seen_inodes:
                estimate += private.files.get(inode, 0)
                seen_inodes.add(inode)
        return WorktreePreview(
            path,
            candidates,
            len(tracked) - len(candidates),
            None,
            estimate,
            status_before,
        )
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        return WorktreePreview(path, [], 0, f"檢查失敗：{exc}", 0, status_before)


def _make_temp(candidate: Candidate) -> Path:
    fd, name = tempfile.mkstemp(prefix=f"{TEMP_PREFIX}{os.getpid()}-", dir=candidate.path.parent)
    os.close(fd)
    temp_path = Path(name)
    try:
        temp_path.unlink()
        msa_worktree_new._clonefile(  # pyright: ignore[reportPrivateUsage]
            candidate.main_path, temp_path
        )
        os.chmod(temp_path, candidate.mode, follow_symlinks=False)
        os.utime(
            temp_path,
            ns=(candidate.mtime_ns, candidate.mtime_ns),
            follow_symlinks=False,
        )
        return temp_path
    except BaseException:
        with suppress(OSError):
            temp_path.unlink(missing_ok=True)
        raise


def _still_same(path: Path, size: int, digest: str) -> bool:
    try:
        info = path.lstat()
        return stat.S_ISREG(info.st_mode) and info.st_size == size and _sha256(path) == digest
    except OSError:
        return False


def _is_open(path: Path) -> bool:
    try:
        result = subprocess.run(
            ["lsof", "-nP", "-t", str(path)],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    return result.returncode == 0 or bool(result.stderr.strip())


def replace_candidate(
    candidate: Candidate,
    *,
    before_replace: Callable[[], None] | None = None,
    check_open: bool = True,
) -> bool:
    """Replace one candidate only while both source and destination still match."""
    temp_path: Path | None = None
    try:
        if not _still_same(candidate.path, candidate.size, candidate.sha256):
            return False
        if not _still_same(candidate.main_path, candidate.size, candidate.sha256):
            return False
        if check_open and _is_open(candidate.path):
            return False
        original = candidate.path.lstat()
        temp_path = _make_temp(candidate)
        if not _still_same(temp_path, candidate.size, candidate.sha256):
            return False
        if before_replace is not None:
            before_replace()
        current = candidate.path.lstat()
        if (current.st_dev, current.st_ino, current.st_size, current.st_mtime_ns) != (
            original.st_dev,
            original.st_ino,
            original.st_size,
            original.st_mtime_ns,
        ):
            return False
        if not _still_same(candidate.path, candidate.size, candidate.sha256):
            return False
        if not _still_same(candidate.main_path, candidate.size, candidate.sha256):
            return False
        if check_open and _is_open(candidate.path):
            return False
        os.replace(temp_path, candidate.path)
        temp_path = None
        return True
    except (OSError, subprocess.SubprocessError):
        return False
    finally:
        if temp_path is not None:
            with suppress(OSError):
                temp_path.unlink(missing_ok=True)


def _cleanup_interrupted_temps(root: Path) -> int:
    removed = 0
    for current, directories, filenames in os.walk(root):
        directories[:] = [name for name in directories if name != ".git"]
        for name in filenames:
            if name.startswith(TEMP_PREFIX):
                target = Path(current) / name
                try:
                    pieces = name.removeprefix(TEMP_PREFIX).split("-", 1)
                    if pieces[0].isdigit():
                        try:
                            os.kill(int(pieces[0]), 0)
                        except ProcessLookupError:
                            pass
                        else:
                            continue
                    if stat.S_ISREG(target.lstat().st_mode):
                        target.unlink()
                        removed += 1
                except OSError:
                    pass
    return removed


def _worktrees() -> list[Path]:
    raw = _git(MAIN_CHECKOUT, "worktree", "list", "--porcelain")
    entries: list[Path] = []
    for line in raw.splitlines():
        if line.startswith(b"worktree "):
            path = Path(os.fsdecode(line[9:])).resolve()
            if path != MAIN_CHECKOUT.resolve():
                entries.append(path)
    return entries


def _index_state(repo: Path) -> tuple[int, int, int, str] | None:
    if not repo.is_dir():
        return None
    index_path = Path(
        os.fsdecode(
            _git(repo, "rev-parse", "--path-format=absolute", "--git-path", "index")
        ).strip()
    )
    info = index_path.lstat()
    return info.st_dev, info.st_ino, info.st_mtime_ns, _sha256(index_path)


def _size_text(size: int) -> str:
    value = float(size)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if value < 1024 or unit == "TiB":
            return f"{size} B" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return f"{size} B"


def _df_line() -> tuple[str, int | None]:
    result = subprocess.run(
        ["df", "-k", str(MAIN_CHECKOUT)],
        capture_output=True,
        text=True,
        check=False,
    )
    lines = result.stdout.strip().splitlines()
    if result.returncode or len(lines) < 2:
        return result.stderr.strip() or "df unavailable", None
    fields = lines[-1].split()
    try:
        available_kib = int(fields[3])
    except (IndexError, ValueError):
        available_kib = None
    return lines[-1], available_kib


def _readonly_command_runner(
    argv: list[str], *, cwd: Path | None = None, timeout: int = 30
) -> subprocess.CompletedProcess[str]:
    if argv and argv[0] == "git":
        argv = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false", *argv[1:]]
    return subprocess.run(
        argv,
        cwd=cwd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def run(*, execute: bool = False) -> int:
    preview_started = time.monotonic()
    manager = msa_delete.DeleteManager(
        msa_delete.Runtime(
            repo=TOOL_REPO,
            protected_file=TOOL_REPO / "tools/protected_paths.txt",
            home=Path.home(),
            trash=Path.home() / ".Trash",
            log_root=MAIN_CHECKOUT / ".task-data/_scratch/msa_delete_log",
            main_checkout=MAIN_CHECKOUT,
            command_runner=_readonly_command_runner,
        )
    )
    paths = _worktrees()
    indexes_before = {path: _index_state(path) for path in [MAIN_CHECKOUT, *paths]}
    manager.prepare_recent_conversation_paths({str(path) for path in paths}, refresh=True)
    manager._batch_cache_enabled = True  # pyright: ignore[reportPrivateUsage]
    manager._batch_worktree_entries = [{"worktree": str(path)} for path in paths]  # pyright: ignore[reportPrivateUsage]
    protections = manager._collect_shared_protections()  # pyright: ignore[reportPrivateUsage]
    if protections.errors:
        previews = [
            WorktreePreview(
                path,
                [],
                0,
                "保護掃描不完整：" + "; ".join(protections.errors),
                0,
                None,
            )
            for path in paths
        ]
    else:
        previews = [_preview_tree(path, manager, protections) for path in paths]
    status_checks = 0
    status_changed: list[Path] = []
    for item in previews:
        if item.status is None:
            continue
        if (
            _git(item.path, "status", "--porcelain=v1", "-z", "--untracked-files=all")
            != item.status
        ):
            status_changed.append(item.path)
        else:
            status_checks += 1
    try:
        indexes_after = {path: _index_state(path) for path in [MAIN_CHECKOUT, *paths]}
    except (OSError, subprocess.SubprocessError, ValueError):
        indexes_after = {}
    changed_indexes = [
        path for path, signature in indexes_before.items() if indexes_after.get(path) != signature
    ]
    paths_after = _worktrees()
    new_paths = sorted(set(paths_after) - set(paths))
    removed_paths = sorted(set(paths) - set(paths_after))
    print(
        "PREVIEW_OWN_WRITES=0 "
        f"indexes_checked={sum(value is not None for value in indexes_before.values())} "
        f"statuses_unchanged={status_checks} "
        f"concurrent_index_changes={len(changed_indexes)} "
        f"concurrent_status_changes={len(status_changed)} "
        f"concurrent_worktree_additions={len(new_paths)} "
        f"concurrent_worktree_removals={len(removed_paths)}"
    )
    for path in changed_indexes:
        print(f"CONCURRENT_INDEX_CHANGE={path}")
    for path in status_changed:
        print(f"CONCURRENT_WORKTREE_STATUS_CHANGE={path}")
    for path in new_paths:
        print(f"CONCURRENT_WORKTREE_ADDED={path}")
    for path in removed_paths:
        print(f"CONCURRENT_WORKTREE_REMOVED={path}")
    preview_elapsed = time.monotonic() - preview_started
    print(f"PREVIEW_ELAPSED_SECONDS={preview_elapsed:.3f}")
    total = sum(item.estimate_bytes for item in previews)
    print("工作樹 | 可共用檔 | 預估收回 | 跳過")
    for item in previews:
        reason = item.reason or (
            f"{item.skipped_files} 個檔案不符合條件" if item.skipped_files else "—"
        )
        print(
            f"{item.path} | {len(item.candidates)} | {_size_text(item.estimate_bytes)} | {reason}"
        )
    candidate_count = sum(len(item.candidates) for item in previews)
    skipped_count = sum(bool(item.reason) for item in previews)
    print(
        f"總計：工作樹 {len(previews)}；可共用檔 {candidate_count}；"
        f"跳過 {skipped_count} 棵；預估 {total} bytes ({total / (1024**3):.3f} GiB)"
    )
    if not execute:
        return 0
    if not sys.stdin.isatty():
        print("拒絕：--execute 需要互動終端機確認。", file=sys.stderr)
        return 2
    print("輸入 y 執行以上清單：", end="", flush=True)
    if sys.stdin.readline().strip() != "y":
        print("已取消。")
        return 1
    before_df, before_available_kib = _df_line()
    changed = 0
    cleaned_temps = sum(
        _cleanup_interrupted_temps(item.path) for item in previews if item.path.is_dir()
    )
    if cleaned_temps:
        print(f"已清理先前中斷留下的暫存檔：{cleaned_temps} 個")
    expected_status = {
        item.path: _git(item.path, "status", "--porcelain=v1", "-z", "--untracked-files=all")
        for item in previews
        if item.path.is_dir()
    }
    for item in previews:
        if item.reason is None:
            opened, error = _open_file_paths(item.path)
            if error:
                print(f"FAIL：無法重新確認開啟中的檔案：{item.path}：{error}")
                return 1
            for candidate in item.candidates:
                if candidate.path.resolve(strict=False) not in opened:
                    changed += replace_candidate(candidate, check_open=False)
        if item.path not in expected_status:
            print(f"FAIL：執行前無法取得 git status：{item.path}")
            return 1
        if (
            _git(item.path, "status", "--porcelain=v1", "-z", "--untracked-files=all")
            != expected_status[item.path]
        ):
            print(f"FAIL：執行後 git status 改變：{item.path}")
            return 1
    after_df, after_available_kib = _df_line()
    print(f"替換成功：{changed} 個檔")
    print(f"df 前：{before_df}")
    print(f"df 後：{after_df}")
    if before_available_kib is not None and after_available_kib is not None:
        delta_bytes = (after_available_kib - before_available_kib) * 1024
        print(f"DF_AVAILABLE_DELTA_BYTES={delta_bytes}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="確認後執行預覽清單")
    args = parser.parse_args()
    return run(execute=args.execute)


if __name__ == "__main__":
    raise SystemExit(main())
