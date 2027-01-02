"""Verify pack.py-compatible archive proofs for tools/msa_delete.py.

Read-only verification module using the Python standard library only.
No dynamic imports are used so static dependency closure checks remain decidable.
"""

# Traditional Chinese messages intentionally use full-width punctuation.
# ruff: noqa: RUF001

from __future__ import annotations

import hashlib
import json
import os
import re
import stat
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

SKIPPED_CACHE_DIRS = frozenset(
    {
        "node_modules",
        ".venv",
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
        ".uv-cache",
    }
)
NON_RELAXABLE_SCRATCH_NAMES = frozenset({"bl77-cloud-v2"})

_MERGE_PENDING_NAME = "MERGE_PENDING.json"
_HOLDER_JSON_SUFFIX = ".holder.json"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_ARCHIVE_SUFFIX = ".tar.zst"


def _reject_json_constant(value: str) -> None:
    raise ValueError(f"非標準 JSON 常數：{value}")


def _is_string_keyed_dict(value: object) -> bool:
    return isinstance(value, dict) and all(
        isinstance(key, str) for key in cast(dict[object, object], value)
    )


def _lexical_absolute(path: Path) -> Path:
    return Path(os.path.abspath(os.path.normpath(str(path))))


def _resolved(path: Path) -> Path:
    try:
        return path.resolve(strict=False)
    except OSError:
        return _lexical_absolute(path)


def _path_aliases(path: Path) -> set[Path]:
    return {_lexical_absolute(path), _resolved(path)}


def _is_ancestor_or_same(parent: Path, child: Path) -> bool:
    return parent == child or parent in child.parents


def _paths_overlap(left: Path, right: Path) -> bool:
    return _is_ancestor_or_same(left, right) or _is_ancestor_or_same(right, left)


def _stat_snapshot(info: os.stat_result) -> tuple[int, int, int, int, int, int, int]:
    return (
        int(info.st_dev),
        int(info.st_ino),
        int(info.st_mode),
        int(info.st_nlink),
        int(info.st_size),
        int(info.st_mtime_ns),
        int(info.st_ctime_ns),
    )


def _sha256_regular_file_nofollow(path: Path, expected: os.stat_result | None = None) -> str:
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, os.O_RDONLY | no_follow)
    digest = hashlib.sha256()
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise OSError(f"檔案不是一般檔案：{path}")
        if expected is not None and _stat_snapshot(before) != _stat_snapshot(expected):
            raise OSError(f"檔案在檢查期間改變：{path}")
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(chunk)
        after = os.fstat(stream.fileno())
        if _stat_snapshot(after) != _stat_snapshot(before):
            raise OSError(f"檔案在計算雜湊期間改變：{path}")
    return digest.hexdigest()


@dataclass(frozen=True)
class EntrySpec:
    kind: str  # "F", "D", or "L"
    mode: int
    size: int
    detail: str  # sha256 for "F", "" for "D", link target for "L"


@dataclass(frozen=True)
class ArchiveRecord:
    proof_dir: Path
    done_path: Path
    archive_path: Path
    hashes_path: Path
    archive_sha256: str
    archive_bytes: int
    items: tuple[str, ...]
    entries_count: int
    at: str


@dataclass(frozen=True)
class ArchiveProofResult:
    verified: bool
    error: str | None = None
    proof_label: str = ""
    records: tuple[ArchiveRecord, ...] = ()
    marker_snapshot: tuple[tuple[str, int, str], ...] = ()
    file_count: int = 0
    total_size_bytes: int = 0
    archive_snapshots: tuple[tuple[Path, int, int, int, int], ...] = ()


def _valid_rel_key(raw_key: str) -> bool:
    if not raw_key or raw_key.startswith("/") or "\x00" in raw_key:
        return False
    parts = raw_key.split("/")
    return all(part not in ("", ".", "..") for part in parts)


def _walk_live_tree(
    target: Path,
    *,
    hash_files: bool,
) -> tuple[
    dict[Path, EntrySpec],
    tuple[tuple[str, int, str], ...],
    int,
    int,
    str | None,
]:
    """Walk target mirroring pack.py's walk() rules.

    Returns (entries_by_abs_path, marker_snapshot, file_count, total_size_bytes, error).
    """
    entries: dict[Path, EntrySpec] = {}
    markers: list[tuple[str, int, str]] = []
    file_count = 0
    total_size = 0
    target_abs = _lexical_absolute(target)

    def add_path(item_path: Path, info: os.stat_result) -> str | None:
        nonlocal file_count, total_size
        mode = stat.S_IMODE(info.st_mode)
        if stat.S_ISLNK(info.st_mode):
            entries[item_path] = EntrySpec("L", mode, 0, os.readlink(item_path))
            return None
        if stat.S_ISDIR(info.st_mode):
            entries[item_path] = EntrySpec("D", mode, 0, "")
            return None
        if stat.S_ISREG(info.st_mode):
            file_count += 1
            total_size += int(info.st_size)
            is_marker = (
                item_path.name == _MERGE_PENDING_NAME
                or item_path.name.endswith(_HOLDER_JSON_SUFFIX)
            )
            digest = ""
            if hash_files or is_marker:
                digest = _sha256_regular_file_nofollow(item_path, info)
            if is_marker:
                rel = (
                    item_path.name
                    if item_path == target_abs
                    else item_path.relative_to(target_abs).as_posix()
                )
                markers.append((rel, int(info.st_size), digest))
            entries[item_path] = EntrySpec("F", mode, int(info.st_size), digest)
            return None
        return f"目標含不支援的特殊檔案：{item_path}"

    try:
        root_info = target_abs.lstat()
        if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode):
            err = add_path(target_abs, root_info)
            if err:
                return {}, (), 0, 0, err
            return entries, tuple(sorted(markers)), file_count, total_size, None

        walk_errors: list[str] = []

        def on_walk_error(exc: OSError) -> None:
            walk_errors.append(str(exc))

        for current, directories, filenames in os.walk(
            target_abs, topdown=True, followlinks=False, onerror=on_walk_error
        ):
            current_path = Path(current)
            dir_info = current_path.lstat()
            err = add_path(current_path, dir_info)
            if err:
                return {}, (), 0, 0, err
            for name in list(directories):
                child = current_path / name
                child_info = child.lstat()
                if stat.S_ISLNK(child_info.st_mode):
                    err = add_path(child, child_info)
                    if err:
                        return {}, (), 0, 0, err
                    directories.remove(name)
                elif name in SKIPPED_CACHE_DIRS and ".git" not in current_path.parts:
                    directories.remove(name)
            for name in filenames:
                child = current_path / name
                child_info = child.lstat()
                err = add_path(child, child_info)
                if err:
                    return {}, (), 0, 0, err
        if walk_errors:
            return {}, (), 0, 0, "無法完整掃描目標：" + "；".join(walk_errors)
    except OSError as exc:
        return {}, (), 0, 0, f"讀取目標失敗：{exc}"

    return entries, tuple(sorted(markers)), file_count, total_size, None


def _derive_unique_root(item_abs: Path, all_entries: dict[str, EntrySpec]) -> Path | None:
    """Find the unique ancestor W such that item_abs.relative_to(W) is in all_entries."""
    matches: list[Path] = []
    for ancestor in item_abs.parents:
        rel_key = item_abs.relative_to(ancestor).as_posix()
        if rel_key in all_entries:
            matches.append(ancestor)
    if len(matches) != 1:
        return None
    return matches[0]


def verify_markers_and_size_unchanged(
    target: Path,
    proof: ArchiveProofResult,
) -> str | None:
    """Fast pre-action recheck verifying archive stat, markers, file count, and size."""
    for archive_path, expected_dev, expected_ino, expected_size, expected_mtime_ns in (
        proof.archive_snapshots
    ):
        try:
            info = archive_path.lstat()
        except OSError as exc:
            return f"封存檔在執行前無法讀取：{archive_path}（{exc}）"
        if not stat.S_ISREG(info.st_mode):
            return f"封存檔在執行前不是一般檔案：{archive_path}"
        if (
            int(info.st_dev),
            int(info.st_ino),
            int(info.st_size),
            int(info.st_mtime_ns),
        ) != (expected_dev, expected_ino, expected_size, expected_mtime_ns):
            return f"封存檔在確認後改變：{archive_path}"

    target_abs = _lexical_absolute(target)
    if not os.path.lexists(target_abs):
        return f"目標在執行前已不存在：{target_abs}"

    _entries, markers, file_count, total_size, error = _walk_live_tree(
        target_abs, hash_files=False
    )
    if error:
        return error
    if file_count != proof.file_count:
        return (
            f"目標檔案數量在確認後改變（預覽 {proof.file_count}，現在 {file_count}）。"
        )
    if total_size != proof.total_size_bytes:
        return (
            "目標檔案總大小在確認後改變"
            f"（預覽 {proof.total_size_bytes} B，現在 {total_size} B）。"
        )
    if markers != proof.marker_snapshot:
        return "目標內的待合併標記或 holder 檔案在確認後改變。"
    return None


class ArchiveProofIndex:
    """Index of one or more pack.py-compatible proof directories."""

    def __init__(self, proof_dirs: Sequence[Path]) -> None:
        self.proof_dirs: tuple[Path, ...] = tuple(_lexical_absolute(p) for p in proof_dirs)
        self.errors: list[str] = []
        self._by_item: dict[Path, list[ArchiveRecord]] = {}
        self._archive_hash_cache: dict[
            Path, tuple[tuple[int, int, int, int, int, int, int], str]
        ] = {}
        self._entries_cache: dict[
            Path,
            tuple[tuple[int, int, int, int, int, int, int], dict[str, EntrySpec]],
        ] = {}
        self._load_all()

    def clear_caches(self) -> None:
        self._archive_hash_cache.clear()
        self._entries_cache.clear()

    def _load_all(self) -> None:
        for proof_dir in self.proof_dirs:
            self._load_one_dir(proof_dir)

    def _load_one_dir(self, proof_dir: Path) -> None:
        try:
            dir_info = proof_dir.lstat()
        except OSError as exc:
            self.errors.append(f"封存證明資料夾無法讀取：{proof_dir}（{exc}）")
            return
        if stat.S_ISLNK(dir_info.st_mode) or not stat.S_ISDIR(dir_info.st_mode):
            self.errors.append(f"封存證明資料夾不是一般資料夾：{proof_dir}")
            return

        done_path = proof_dir / "done.jsonl"
        try:
            done_info = done_path.lstat()
        except OSError as exc:
            self.errors.append(f"找不到或無法讀取 {done_path}：{exc}")
            return
        if not stat.S_ISREG(done_info.st_mode):
            self.errors.append(f"證明清單不是一般檔案：{done_path}")
            return

        try:
            raw_text = done_path.read_text(encoding="utf-8")
        except (OSError, UnicodeError) as exc:
            self.errors.append(f"無法讀取 {done_path}：{exc}")
            return

        for line_number, line in enumerate(raw_text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            try:
                parsed = json.loads(stripped, parse_constant=_reject_json_constant)
            except (json.JSONDecodeError, ValueError) as exc:
                self.errors.append(f"{done_path} 第 {line_number} 行 JSON 無效：{exc}")
                continue
            if not _is_string_keyed_dict(parsed):
                self.errors.append(f"{done_path} 第 {line_number} 行必須是 JSON 物件。")
                continue
            obj = cast(dict[str, object], parsed)
            archive_name = obj.get("archive")
            archive_sha256 = obj.get("sha256")
            archive_bytes = obj.get("bytes")
            items = obj.get("items")
            entries_count = obj.get("entries")
            at_value = obj.get("at", "")
            if (
                not isinstance(archive_name, str)
                or not archive_name.endswith(_ARCHIVE_SUFFIX)
                or "/" in archive_name
                or "\\" in archive_name
                or archive_name in (".", "..")
            ):
                self.errors.append(f"{done_path} 第 {line_number} 行 archive 檔名無效。")
                continue
            if not isinstance(archive_sha256, str) or not _SHA256_RE.fullmatch(archive_sha256):
                self.errors.append(f"{done_path} 第 {line_number} 行 sha256 無效。")
                continue
            if type(archive_bytes) is not int or archive_bytes < 0:
                self.errors.append(f"{done_path} 第 {line_number} 行 bytes 無效。")
                continue
            if type(entries_count) is not int or entries_count <= 0:
                self.errors.append(f"{done_path} 第 {line_number} 行 entries 無效。")
                continue
            if (
                not isinstance(items, list)
                or not items
                or not all(
                    isinstance(x, str) and Path(x).is_absolute()
                    for x in cast(list[object], items)
                )
            ):
                self.errors.append(f"{done_path} 第 {line_number} 行 items 無效。")
                continue
            if not isinstance(at_value, str):
                at_value = ""

            item_tuple = tuple(cast(list[str], items))
            prefix = archive_name[: -len(_ARCHIVE_SUFFIX)]
            archive_path = proof_dir / archive_name
            hashes_path = proof_dir / f"{prefix}.hashes.jsonl"
            record = ArchiveRecord(
                proof_dir=proof_dir,
                done_path=done_path,
                archive_path=archive_path,
                hashes_path=hashes_path,
                archive_sha256=archive_sha256,
                archive_bytes=archive_bytes,
                items=item_tuple,
                entries_count=entries_count,
                at=at_value,
            )
            for item_str in item_tuple:
                for alias in _path_aliases(Path(item_str)):
                    self._by_item.setdefault(alias, []).append(record)

    def _verify_archive_file(
        self, record: ArchiveRecord
    ) -> tuple[tuple[Path, int, int, int, int] | None, str | None]:
        path = record.archive_path
        try:
            info = path.lstat()
        except OSError as exc:
            return None, f"封存檔不存在或無法讀取：{path}（{exc}）"
        if not stat.S_ISREG(info.st_mode):
            return None, f"封存檔不是一般檔案：{path}"
        if int(info.st_size) != record.archive_bytes:
            return (
                None,
                f"封存檔大小與 done.jsonl 不符：{path} "
                f"（預期 {record.archive_bytes} B，實際 {info.st_size} B）",
            )
        snap = _stat_snapshot(info)
        cached = self._archive_hash_cache.get(path)
        if cached is not None and cached[0] == snap:
            digest = cached[1]
        else:
            try:
                digest = _sha256_regular_file_nofollow(path, info)
            except OSError as exc:
                return None, f"無法計算封存檔 SHA-256：{path}（{exc}）"
            self._archive_hash_cache[path] = (snap, digest)
        if digest != record.archive_sha256:
            return (
                None,
                f"封存檔 SHA-256 與 done.jsonl 不符：{path}（可能損壞）",
            )
        return (
            (path, int(info.st_dev), int(info.st_ino), int(info.st_size), int(info.st_mtime_ns)),
            None,
        )

    def _load_hashes_file(
        self, record: ArchiveRecord
    ) -> tuple[dict[str, EntrySpec] | None, str | None]:
        path = record.hashes_path
        try:
            info = path.lstat()
        except OSError as exc:
            return None, f"雜湊清單不存在或無法讀取：{path}（{exc}）"
        if not stat.S_ISREG(info.st_mode):
            return None, f"雜湊清單不是一般檔案：{path}"
        snap = _stat_snapshot(info)
        cached = self._entries_cache.get(path)
        if cached is not None and cached[0] == snap:
            return cached[1], None

        entries: dict[str, EntrySpec] = {}
        try:
            with path.open("r", encoding="utf-8") as handle:
                for line_number, line in enumerate(handle, start=1):
                    stripped = line.strip()
                    if not stripped:
                        continue
                    row = json.loads(stripped, parse_constant=_reject_json_constant)
                    if not isinstance(row, list) or len(cast(list[object], row)) != 5:
                        return None, f"{path} 第 {line_number} 行格式無效。"
                    rel_key, kind, mode, size, detail = cast(list[object], row)
                    if not isinstance(rel_key, str) or not _valid_rel_key(rel_key):
                        return None, f"{path} 第 {line_number} 行路徑無效。"
                    if rel_key in entries:
                        return None, f"{path} 第 {line_number} 行路徑重複：{rel_key}"
                    if kind not in ("F", "D", "L"):
                        return None, f"{path} 第 {line_number} 行型態無效：{kind}"
                    if type(mode) is not int or not (0 <= mode <= 0o7777):
                        return None, f"{path} 第 {line_number} 行權限無效：{mode}"
                    if type(size) is not int or size < 0:
                        return None, f"{path} 第 {line_number} 行大小無效：{size}"
                    if not isinstance(detail, str):
                        return None, f"{path} 第 {line_number} 行內容欄位無效。"
                    if kind == "F" and not _SHA256_RE.fullmatch(detail):
                        return None, f"{path} 第 {line_number} 行 SHA-256 無效。"
                    if kind == "D" and (size != 0 or detail != ""):
                        return None, f"{path} 第 {line_number} 行目錄欄位無效。"
                    if kind == "L" and size != 0:
                        return None, f"{path} 第 {line_number} 行連結欄位無效。"
                    entries[rel_key] = EntrySpec(kind, mode, size, detail)
        except (OSError, UnicodeError, json.JSONDecodeError, ValueError) as exc:
            return None, f"無法解析雜湊清單 {path}：{exc}"

        if len(entries) != record.entries_count:
            return (
                None,
                f"雜湊清單項目數與 done.jsonl 不符：{path} "
                f"（預期 {record.entries_count}，實際 {len(entries)}）",
            )
        self._entries_cache[path] = (snap, entries)
        return entries, None

    def _containment_error(self, target: Path, record: ArchiveRecord) -> str | None:
        target_aliases = _path_aliases(target)
        for label, proof_path in (
            ("封存檔", record.archive_path),
            ("雜湊清單", record.hashes_path),
            ("證明清單", record.done_path),
        ):
            for target_alias in target_aliases:
                for proof_alias in _path_aliases(proof_path):
                    if _paths_overlap(target_alias, proof_alias):
                        return f"{label}位於要刪除的目標內（或與目標重疊）：{proof_path}"
        return None

    def _verify_direct(
        self,
        target: Path,
        record: ArchiveRecord,
        *,
        containment_target: Path | None = None,
    ) -> ArchiveProofResult:
        containment = self._containment_error(containment_target or target, record)
        if containment:
            return ArchiveProofResult(verified=False, error=containment)

        archive_snap, archive_error = self._verify_archive_file(record)
        if archive_error or archive_snap is None:
            return ArchiveProofResult(verified=False, error=archive_error)

        all_entries, hashes_error = self._load_hashes_file(record)
        if hashes_error or all_entries is None:
            return ArchiveProofResult(verified=False, error=hashes_error)

        target_abs = _lexical_absolute(target)
        workspace_root = _derive_unique_root(target_abs, all_entries)
        if workspace_root is None:
            return ArchiveProofResult(
                verified=False,
                error=f"無法從雜湊清單唯一推得 {target_abs} 的相對根目錄：{record.hashes_path}",
            )
        target_rel = target_abs.relative_to(workspace_root).as_posix()
        prefix = target_rel + "/"
        expected: dict[str, EntrySpec] = {
            rel_key: spec
            for rel_key, spec in all_entries.items()
            if rel_key == target_rel or rel_key.startswith(prefix)
        }
        if not expected:
            return ArchiveProofResult(
                verified=False,
                error=f"雜湊清單找不到目標項目：{target_abs}",
            )

        live_abs, markers, file_count, total_size, walk_error = _walk_live_tree(
            target_abs, hash_files=True
        )
        if walk_error:
            return ArchiveProofResult(verified=False, error=walk_error)

        live: dict[str, EntrySpec] = {
            item_path.relative_to(workspace_root).as_posix(): spec
            for item_path, spec in live_abs.items()
        }

        expected_keys = set(expected)
        live_keys = set(live)
        missing = sorted(expected_keys - live_keys)
        if missing:
            return ArchiveProofResult(
                verified=False,
                error=f"目標缺少封存清單中的檔案（共 {len(missing)} 項，例：{missing[0]}）",
            )
        extra = sorted(live_keys - expected_keys)
        if extra:
            return ArchiveProofResult(
                verified=False,
                error=f"目標多了封存清單以外的檔案（共 {len(extra)} 項，例：{extra[0]}）",
            )

        for rel_key in sorted(expected_keys):
            exp = expected[rel_key]
            got = live[rel_key]
            if got.kind != exp.kind:
                return ArchiveProofResult(
                    verified=False,
                    error=f"項目型態不符：{rel_key}（預期 {exp.kind}，實際 {got.kind}）",
                )
            if got.mode != exp.mode:
                return ArchiveProofResult(
                    verified=False,
                    error=f"項目權限不符：{rel_key}（預期 {oct(exp.mode)}，實際 {oct(got.mode)}）",
                )
            if got.size != exp.size:
                return ArchiveProofResult(
                    verified=False,
                    error=f"項目大小不符：{rel_key}（預期 {exp.size} B，實際 {got.size} B）",
                )
            if got.detail != exp.detail:
                label = "SHA-256" if exp.kind == "F" else "連結目標"
                return ArchiveProofResult(
                    verified=False,
                    error=f"項目 {label} 不符：{rel_key}",
                )

        proof_label = f"{record.archive_path} ({record.done_path})"
        return ArchiveProofResult(
            verified=True,
            proof_label=proof_label,
            records=(record,),
            marker_snapshot=markers,
            file_count=file_count,
            total_size_bytes=total_size,
            archive_snapshots=(archive_snap,),
        )

    def verify_target(
        self,
        target: Path,
        *,
        scratch_root: Path | None = None,
    ) -> ArchiveProofResult:
        if self.errors:
            return ArchiveProofResult(
                verified=False,
                error="封存證明清單載入失敗：" + "；".join(self.errors),
            )

        target_abs = _lexical_absolute(target)
        target_aliases = _path_aliases(target_abs)
        if scratch_root is not None:
            for name in NON_RELAXABLE_SCRATCH_NAMES:
                protected_item = _lexical_absolute(scratch_root / name)
                if any(
                    _paths_overlap(candidate, protected_alias)
                    for candidate in target_aliases
                    for protected_alias in _path_aliases(protected_item)
                ):
                    return ArchiveProofResult(
                        verified=False,
                        error=f"{name} 永久保留，封存證明不放寬。",
                    )

        direct_records: list[ArchiveRecord] = []
        seen_keys: set[tuple[Path, str]] = set()
        for alias in target_aliases:
            for record in self._by_item.get(alias, ()):
                dedup_key = (record.archive_path, record.archive_sha256)
                if dedup_key not in seen_keys:
                    seen_keys.add(dedup_key)
                    direct_records.append(record)

        if direct_records:
            last_error: str | None = None
            for record in direct_records:
                result = self._verify_direct(target_abs, record)
                if result.verified:
                    return result
                last_error = result.error
            return ArchiveProofResult(
                verified=False,
                error=last_error or "封存證明核對失敗。",
            )

        # Composite directory support: every direct child must be individually verified
        # with zero extra top-level entries (including dotfiles).
        try:
            root_info = target_abs.lstat()
        except OSError as exc:
            return ArchiveProofResult(verified=False, error=f"無法讀取目標：{exc}")
        if not stat.S_ISDIR(root_info.st_mode) or stat.S_ISLNK(root_info.st_mode):
            return ArchiveProofResult(
                verified=False,
                error=f"封存證明找不到此目標：{target_abs}",
            )
        try:
            children = sorted(target_abs.iterdir(), key=lambda p: p.name)
        except OSError as exc:
            return ArchiveProofResult(verified=False, error=f"無法列出目標子項目：{exc}")
        if not children:
            return ArchiveProofResult(
                verified=False,
                error=f"封存證明找不到此目標：{target_abs}",
            )

        child_records: list[ArchiveRecord] = []
        child_snaps: dict[Path, tuple[Path, int, int, int, int]] = {}
        child_markers: list[tuple[str, int, str]] = []
        total_files = 0
        total_bytes = 0
        labels: list[str] = []
        for child in children:
            child_candidates: list[ArchiveRecord] = []
            for alias in _path_aliases(child):
                child_candidates.extend(self._by_item.get(alias, ()))
            if not child_candidates:
                return ArchiveProofResult(
                    verified=False,
                    error=f"封存證明找不到目標及其子項目：{child}",
                )
            matched: ArchiveProofResult | None = None
            child_err: str | None = None
            for candidate in child_candidates:
                res = self._verify_direct(child, candidate, containment_target=target_abs)
                if res.verified:
                    matched = res
                    break
                child_err = res.error
            if matched is None:
                return ArchiveProofResult(
                    verified=False,
                    error=child_err or f"子項目封存證明核對失敗：{child}",
                )
            child_records.extend(matched.records)
            for snap in matched.archive_snapshots:
                child_snaps[snap[0]] = snap
            for rel, size, digest in matched.marker_snapshot:
                child_markers.append((f"{child.name}/{rel}", size, digest))
            total_files += matched.file_count
            total_bytes += matched.total_size_bytes
            if matched.proof_label not in labels:
                labels.append(matched.proof_label)

        return ArchiveProofResult(
            verified=True,
            proof_label="、".join(labels),
            records=tuple(child_records),
            marker_snapshot=tuple(sorted(child_markers)),
            file_count=total_files,
            total_size_bytes=total_bytes,
            archive_snapshots=tuple(sorted(child_snaps.values(), key=lambda s: str(s[0]))),
        )
