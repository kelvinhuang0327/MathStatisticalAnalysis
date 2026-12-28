"""Preview or move individually cloud-verified database files to Trash.

This tool is intentionally narrower than msa_delete.py. It only considers
regular files below data/databases/legacy, imported, and backups, and every
candidate must still match both the local evidence and its live cloud archive.
"""

# ruff: noqa: RUF001

from __future__ import annotations

import argparse
import ast
import base64
import binascii
import csv
import hashlib
import io
import json
import os
import re
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import tokenize
import unicodedata
import uuid
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal, TextIO, cast

if __package__:
    from . import msa_backup_retention
    from .msa_delete import (
        CONFIRMATION_TIMEOUT_SECONDS,
        _is_interactive,  # pyright: ignore[reportPrivateUsage]
        _read_confirmation,  # pyright: ignore[reportPrivateUsage]
    )
    from .msa_space_snapshot import private_size_for_path
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools import msa_backup_retention
    from tools.msa_delete import (
        CONFIRMATION_TIMEOUT_SECONDS,
        _is_interactive,  # pyright: ignore[reportPrivateUsage]
        _read_confirmation,  # pyright: ignore[reportPrivateUsage]
    )
    from tools.msa_space_snapshot import private_size_for_path

TOOL_NAME = "msa_cloud_verified_delete"
LOG_RELATIVE_PATH = Path(".task-data/_scratch/msa_delete_log")
LOG_FILE_NAME = "msa_delete.jsonl"
EXECUTE_LOCK_NAME = "cloud_verified_delete.execute.lock"
SECONDARY_DRIVE_ROOT_ID = "1vMly7Qh_H9lVcqsWlWnxl0ZW0e--JC_i"
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_MANIFEST_A = re.compile(r"^([0-9a-fA-F]{64})\s+(RAW|ZST)\s+(.+)$")
_MANIFEST_B = re.compile(r"^(RAW|ZST)\s+(.+?)\s+([0-9a-fA-F]{64})$")
_ALLOWED_KINDS = frozenset({"legacy", "imported", "backups"})
_SPECIAL_BACKUP_NAMES = ("ARCHIVE_INDEX",)
_MAX_LSOF_OUTPUT_BYTES = 1_048_576

CommandRunner = Callable[..., subprocess.CompletedProcess[str]]
PrivateSize = Callable[[Path], int | None]
Clock = Callable[[], datetime]
OpenState = Literal["OPEN", "CLEAR", "UNKNOWN"]
OpenIdentity = tuple[int, int, int, int]


@dataclass(frozen=True)
class OpenObservation:
    state: OpenState
    reason: str
    identity: OpenIdentity | None


@dataclass(frozen=True)
class _OpenCoverageEvidence:
    executable: str
    paths: tuple[str, ...]
    argv: tuple[str, ...]
    returncode: int
    identities: tuple[tuple[str, OpenIdentity], ...]
    stdout_sha256: str
    output_complete: bool
    all_processes_visible: bool
    target_scope_complete: bool
    permission_errors_absent: bool

    def validates(
        self,
        executable: str,
        paths: Sequence[Path],
        argv: Sequence[str],
        result: subprocess.CompletedProcess[str],
        identities: Mapping[str, OpenIdentity],
    ) -> bool:
        return (
            self.executable == executable
            and self.paths == tuple(str(path) for path in paths)
            and self.argv == tuple(argv)
            and self.returncode == result.returncode == 0
            and self.identities == tuple(sorted(identities.items()))
            and self.stdout_sha256 == hashlib.sha256(result.stdout.encode("utf-8")).hexdigest()
            and self.output_complete
            and self.all_processes_visible
            and self.target_scope_complete
            and self.permission_errors_absent
        )


OpenCoverageProbe = Callable[
    [
        str,
        Sequence[Path],
        Sequence[str],
        subprocess.CompletedProcess[str],
        Mapping[str, OpenIdentity],
    ],
    _OpenCoverageEvidence | None,
]


@dataclass(frozen=True)
class Runtime:
    """Filesystem and command access; all paths are injectable for unit tests."""

    repo: Path
    home: Path
    trash: Path
    log_root: Path
    protected_file: Path
    database_locations_file: Path
    command_runner: CommandRunner | None = None
    private_size: PrivateSize = private_size_for_path
    now: Clock = lambda: datetime.now(UTC)
    cloud_root_ids: tuple[str | None, ...] = (None, SECONDARY_DRIVE_ROOT_ID)
    reference_root: Path | None = None
    lsof_executable: str | None = None
    open_coverage_probe: OpenCoverageProbe | None = None

    @property
    def databases_root(self) -> Path:
        return self.repo / "data" / "databases"

    @property
    def log_file(self) -> Path:
        return self.log_root / LOG_FILE_NAME

    @property
    def execute_lock(self) -> Path:
        return self.log_root / EXECUTE_LOCK_NAME


@dataclass(frozen=True)
class CloudLocation:
    batch: str
    root_id: str | None
    object_path: str
    object_sha256: str
    raw_sha256: str
    member_path: str | None
    compressed: bool

    def as_dict(self) -> dict[str, object]:
        return {
            "batch": self.batch,
            "drive_root_folder_id": self.root_id,
            "object_path": self.object_path,
            "object_sha256": self.object_sha256,
            "raw_sha256": self.raw_sha256,
            "member_path": self.member_path,
            "compressed": self.compressed,
        }


@dataclass(frozen=True)
class CloudBatch:
    batch: str
    root_id: str | None
    catalog: dict[str, list[dict[str, str]]]
    sums: dict[tuple[str, str], str]
    objects: dict[str, dict[str, object]]
    error: str | None = None


@dataclass(frozen=True)
class Decision:
    allowed: bool
    target: str
    path: Path | None
    action: str
    reason: str
    logical_bytes: int | None
    private_bytes: int | None
    relative_path: str | None = None
    evidence_sha256: str | None = None
    cloud: CloudLocation | None = None
    stat_signature: tuple[int, int, int, int] | None = None


@dataclass(frozen=True)
class Plan:
    category: str
    evidence_path: Path
    evidence_signature: tuple[int, int, int, str]
    rows: tuple[dict[str, object], ...]
    decisions: tuple[Decision, ...]
    reference_details: dict[str, tuple[str, ...]]
    environment_errors: tuple[str, ...]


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
    except (OSError, subprocess.TimeoutExpired) as exc:
        return subprocess.CompletedProcess(argv, 127, "", str(exc))


def default_runtime(repo: Path | None = None, reference_root: Path | None = None) -> Runtime:
    root = (repo or Path(__file__).resolve().parents[1]).resolve()
    home = Path.home()
    return Runtime(
        repo=root,
        home=home,
        trash=home / ".Trash",
        log_root=root / LOG_RELATIVE_PATH,
        protected_file=root / "tools" / "protected_paths.txt",
        database_locations_file=root / "data" / "databases" / "database-locations.json",
        reference_root=reference_root.resolve() if reference_root else None,
    )


def _runner(runtime: Runtime) -> CommandRunner:
    return runtime.command_runner or _default_command_runner


def _json_roundtrip(value: object) -> object:
    return json.loads(json.dumps(value, ensure_ascii=False, sort_keys=True))


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(4 * 1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _evidence_signature(path: Path) -> tuple[int, int, int, str]:
    info = path.stat()
    return info.st_ino, info.st_size, info.st_mtime_ns, _sha256_file(path)


def _read_evidence(path: Path) -> list[dict[str, object]]:
    rows: list[dict[str, object]] = []
    with path.open("r", encoding="utf-8") as stream:
        for line_number, line in enumerate(stream, start=1):
            if not line.strip():
                continue
            try:
                value = json.loads(line)
            except json.JSONDecodeError as exc:
                raise ValueError(f"證據檔第 {line_number} 行不是合法 JSON") from exc
            if not isinstance(value, dict):
                raise ValueError(f"證據檔第 {line_number} 行不是 JSON 物件")
            rows.append(cast(dict[str, object], value))
    return rows


def _category_for_record(record: dict[str, object]) -> str | None:
    value = record.get("source_decision_category", record.get("decision_category"))
    return value if isinstance(value, str) else None


def _selected_rows(
    evidence_path: Path, category: str
) -> tuple[list[dict[str, object]], tuple[int, int, int, str]]:
    rows = _read_evidence(evidence_path)
    selected = [row for row in rows if _category_for_record(row) == category]
    return selected, _evidence_signature(evidence_path)


def _parse_manifest(text: str) -> dict[tuple[str, str], str]:
    values: dict[tuple[str, str], str] = {}
    for line in text.splitlines():
        value = line.strip()
        match = _MANIFEST_A.match(value)
        if match:
            digest, kind, item_path = match.groups()
        else:
            match_b = _MANIFEST_B.match(value)
            if not match_b:
                continue
            kind, item_path, digest = match_b.groups()
        values[(kind, item_path)] = digest.lower()
    return values


def _sha256_from_hashes(value: object) -> str | None:
    if not isinstance(value, dict):
        return None
    hashes = cast(dict[str, object], value)
    for key, digest in hashes.items():
        normalized = str(key).replace("-", "").replace("_", "").lower()
        if normalized == "sha256" and isinstance(digest, str):
            return digest.lower()
    return None


def _remote_path(batch: str, child: str | None = None) -> str:
    suffix = f"/{child}" if child else ""
    return f"msa-gdrive:{batch}{suffix}"


def _run_rclone(
    runtime: Runtime,
    args: list[str],
    *,
    root_id: str | None,
    timeout: int = 900,
) -> subprocess.CompletedProcess[str]:
    command = ["rclone", *args]
    if root_id:
        command.extend(["--drive-root-folder-id", root_id])
    return _runner(runtime)(command, cwd=runtime.repo, timeout=timeout)


def _object_index(items: object) -> dict[str, dict[str, object]]:
    if not isinstance(items, list):
        return {}
    result: dict[str, dict[str, object]] = {}
    for item in cast(list[object], items):
        if not isinstance(item, dict):
            continue
        obj = cast(dict[str, object], item)
        raw_path = obj.get("Path", obj.get("Name"))
        if not isinstance(raw_path, str):
            continue
        relative = raw_path.lstrip("./")
        result[relative] = {
            "path": relative,
            "size": obj.get("Size"),
            "hashes": obj.get("Hashes") or {},
        }
    return result


def _load_cloud_batch(
    runtime: Runtime,
    batch: str,
    root_id: str | None,
) -> CloudBatch:
    remote = _remote_path(batch)
    listing = _run_rclone(
        runtime,
        ["lsjson", "--hash", "--recursive", "--files-only", remote],
        root_id=root_id,
    )
    if listing.returncode != 0:
        detail = listing.stderr.strip() or "rclone lsjson 失敗"
        return CloudBatch(batch, root_id, {}, {}, {}, detail)
    try:
        indexed = _object_index(json.loads(listing.stdout or "[]"))
    except json.JSONDecodeError:
        return CloudBatch(batch, root_id, {}, {}, {}, "rclone lsjson 回傳的 JSON 無效")
    catalog_names = sorted(name for name in indexed if Path(name).name.startswith("01 CATALOG "))
    sums_names = sorted(name for name in indexed if Path(name).name.startswith("03 SHA256SUMS "))
    if len(catalog_names) != 1 or len(sums_names) != 1:
        return CloudBatch(batch, root_id, {}, {}, indexed, "批次缺少唯一的 CATALOG 或 SHA256SUMS")
    catalog_cp = _run_rclone(
        runtime,
        ["cat", _remote_path(batch, catalog_names[0])],
        root_id=root_id,
        timeout=300,
    )
    sums_cp = _run_rclone(
        runtime,
        ["cat", _remote_path(batch, sums_names[0])],
        root_id=root_id,
        timeout=300,
    )
    if catalog_cp.returncode != 0 or sums_cp.returncode != 0:
        detail = (
            catalog_cp.stderr.strip() or sums_cp.stderr.strip() or "rclone cat 讀取批次清單失敗"
        )
        return CloudBatch(batch, root_id, {}, {}, indexed, detail)
    try:
        catalog_rows = list(csv.DictReader(io.StringIO(catalog_cp.stdout.lstrip("\ufeff"))))
    except csv.Error as exc:
        return CloudBatch(batch, root_id, {}, {}, indexed, f"CATALOG CSV 無效：{exc}")
    catalog: dict[str, list[dict[str, str]]] = {}
    for row in catalog_rows:
        relative = row.get("keeper_relpath", "")
        if relative:
            catalog.setdefault(relative, []).append(row)
    return CloudBatch(
        batch,
        root_id,
        catalog,
        _parse_manifest(sums_cp.stdout),
        indexed,
    )


def _cloud_for_record(
    runtime: Runtime,
    record: dict[str, object],
    relative_path: str,
    raw_sha256: str,
    cache: dict[tuple[str, str | None], CloudBatch],
    *,
    refresh: bool,
) -> tuple[CloudLocation | None, str]:
    matches_value = record.get("cloud_matches")
    if not isinstance(matches_value, list) or not matches_value:
        return None, "證據沒有雲端批次配對"
    matches = cast(list[object], matches_value)
    errors: list[str] = []
    for value in matches:
        if not isinstance(value, dict):
            continue
        match = cast(dict[str, object], value)
        batch = match.get("batch")
        if not isinstance(batch, str) or not batch:
            continue
        for root_id in runtime.cloud_root_ids:
            key = (batch, root_id)
            if refresh or key not in cache:
                cache[key] = _load_cloud_batch(runtime, batch, root_id)
            cloud_batch = cache[key]
            if cloud_batch.error:
                errors.append(f"{batch}: {cloud_batch.error}")
                continue
            manifest_raw = cloud_batch.sums.get(("RAW", relative_path))
            if manifest_raw != raw_sha256:
                errors.append(f"{batch}: RAW SHA256SUMS 與本機雜湊不同")
                continue
            for catalog in cloud_batch.catalog.get(relative_path, []):
                raw_catalog = (
                    catalog.get("raw_sha256", "").lower() or catalog.get("sha256", "").lower()
                )
                if raw_catalog != raw_sha256:
                    continue
                drive_name = catalog.get("drive_file_name", "")
                zst_sha = catalog.get("zst_sha256", "").lower()
                zst_bytes_text = catalog.get("zst_bytes", "")
                raw_index = relative_path.endswith("/INDEX.json") and not zst_sha
                if raw_index:
                    candidates = [
                        (name, item)
                        for name, item in cloud_batch.objects.items()
                        if Path(name).name.startswith("02 INDEX ")
                        and _sha256_from_hashes(item.get("hashes")) == raw_sha256
                    ]
                    if not candidates:
                        errors.append(f"{batch}: INDEX 雲端副本不存在或 SHA-256 不同")
                        continue
                    object_path, object_item = candidates[0]
                    expected_bytes = catalog.get("raw_bytes", "")
                    remote_sha = _sha256_from_hashes(object_item.get("hashes"))
                    remote_size = _integer(object_item.get("size"))
                    expected_size = _integer(expected_bytes)
                    if (
                        remote_sha is None
                        or remote_sha != raw_sha256
                        or (expected_size is not None and remote_size != expected_size)
                    ):
                        errors.append(f"{batch}: INDEX 雲端物件大小或雜湊不同")
                        continue
                    return (
                        CloudLocation(
                            batch,
                            root_id,
                            object_path,
                            remote_sha,
                            raw_sha256,
                            None,
                            False,
                        ),
                        "",
                    )
                manifest_zst = cloud_batch.sums.get(("ZST", f"files/{drive_name}"))
                if not drive_name or not _SHA256_RE.fullmatch(zst_sha):
                    continue
                if manifest_zst != zst_sha:
                    errors.append(f"{batch}: ZST SHA256SUMS 與 CATALOG 不同")
                    continue
                object_path = catalog.get("cloud_object_path") or f"files/{drive_name}"
                object_item = cloud_batch.objects.get(object_path)
                if object_item is None:
                    errors.append(f"{batch}: 雲端物件不存在")
                    continue
                remote_sha = _sha256_from_hashes(object_item.get("hashes"))
                remote_size = _integer(object_item.get("size"))
                expected_size = _integer(zst_bytes_text)
                if (
                    remote_sha is None
                    or remote_sha != zst_sha
                    or expected_size is None
                    or remote_size != expected_size
                ):
                    errors.append(f"{batch}: 雲端物件大小或 SHA-256 與 CATALOG 不同")
                    continue
                member = catalog.get("archive_member") or None
                return (
                    CloudLocation(
                        batch,
                        root_id,
                        object_path,
                        remote_sha,
                        raw_sha256,
                        member,
                        True,
                    ),
                    "",
                )
    if errors:
        return None, "；".join(dict.fromkeys(errors))
    return None, "證據中的雲端批次找不到該原始路徑"


def _integer(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.isdigit():
        return int(value)
    return None


def _collect_absolute_paths(value: object, home: Path) -> set[Path]:
    found: set[Path] = set()
    if isinstance(value, str):
        stripped = value.strip()
        if stripped.startswith(("{", "[")):
            try:
                parsed: object = json.loads(stripped)
            except json.JSONDecodeError:
                parsed = None
            if parsed is not None:
                found.update(_collect_absolute_paths(parsed, home))
        candidate = Path(stripped)
        if stripped.startswith("~/"):
            candidate = home / stripped[2:]
        if candidate.is_absolute():
            found.add(Path(os.path.normpath(str(candidate))))
    elif isinstance(value, dict):
        for key, item in cast(dict[object, object], value).items():
            found.update(_collect_absolute_paths(key, home))
            found.update(_collect_absolute_paths(item, home))
    elif isinstance(value, list):
        for item in cast(list[object], value):
            found.update(_collect_absolute_paths(item, home))
    return found


def _read_protected_paths(runtime: Runtime) -> tuple[set[Path], str | None]:
    try:
        lines = runtime.protected_file.read_text(encoding="utf-8").splitlines()
    except OSError as exc:
        return set(), f"無法讀取 protected_paths.txt：{exc}"
    protected: set[Path] = set()
    for line in lines:
        value = line.strip()
        if not value or value.startswith("#"):
            continue
        path = Path(value)
        if value.startswith("~/"):
            path = runtime.home / value[2:]
        elif not path.is_absolute():
            continue
        protected.add(Path(os.path.normpath(str(path))))
    return protected, None


def _read_registered_paths(runtime: Runtime) -> tuple[set[Path], str | None]:
    try:
        value = json.loads(runtime.database_locations_file.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return set(), f"無法讀取 database-locations.json：{exc}"
    return _collect_absolute_paths(value, runtime.home), None


def _path_is_within(path: Path, parent: Path) -> bool:
    try:
        path.resolve(strict=False).relative_to(parent.resolve(strict=False))
        return True
    except ValueError:
        return False


def _is_protected(
    runtime: Runtime,
    path: Path,
    protected_paths: set[Path],
    registered_paths: set[Path],
) -> str | None:
    data_root = runtime.repo / "data"
    for protected in protected_paths:
        # The project-wide data/ guard is narrowed only by this tool's explicit
        # three-directory allowlist. Every other protected entry still applies.
        if protected.resolve(strict=False) == data_root.resolve(strict=False):
            continue
        if _path_is_within(path, protected):
            return f"命中 tools/protected_paths.txt：{protected}"
    for registered in registered_paths:
        if path.resolve(strict=False) == registered.resolve(strict=False):
            return "database-locations.json 已登記此資料庫"
        if registered.is_dir() and _path_is_within(path, registered):
            return "database-locations.json 已登記此資料庫目錄"
    return None


def _scope_kind(runtime: Runtime, path: Path) -> str | None:
    for kind in sorted(_ALLOWED_KINDS):
        allowed_root = runtime.databases_root / kind
        if _path_is_within(path, allowed_root):
            return kind
    return None


def _path_safety(
    runtime: Runtime,
    record: dict[str, object],
    protected_paths: set[Path],
    registered_paths: set[Path],
) -> tuple[Path | None, str | None, str | None]:
    raw_path = record.get("path")
    kind = record.get("kind")
    if not isinstance(raw_path, str) or not raw_path:
        return None, None, "證據缺少絕對檔案路徑"
    path = Path(raw_path)
    if not path.is_absolute() or Path(os.path.normpath(raw_path)) != path:
        return path, None, "證據路徑不是正規化的絕對路徑"
    actual_kind = _scope_kind(runtime, path)
    if actual_kind is None or actual_kind not in _ALLOWED_KINDS:
        return path, None, "路徑不在 legacy/imported/backups 三個允許目錄"
    if kind != actual_kind:
        return path, None, "證據 kind 與實際資料夾不一致"
    try:
        if path.is_symlink():
            return path, None, "符號連結不處理"
        allowed_root = runtime.databases_root / actual_kind
        if allowed_root.is_symlink() or runtime.databases_root.is_symlink():
            return path, None, "資料庫目錄含符號連結，不處理"
        resolved = path.resolve(strict=True)
        if not _path_is_within(resolved, allowed_root):
            return path, None, "解析後路徑離開允許目錄"
        parent = path.parent
        while parent != allowed_root:
            if parent.is_symlink():
                return path, None, "父目錄是符號連結，不處理"
            if parent == parent.parent:
                return path, None, "路徑父目錄不在允許範圍"
            parent = parent.parent
        info = path.lstat()
    except OSError as exc:
        return path, None, f"無法安全檢查目標：{exc}"
    if not stat.S_ISREG(info.st_mode):
        return path, None, "目標不是一般檔案"
    if actual_kind == "backups":
        name = path.name
        if name.endswith((".gz", ".sha256", ".original.sha256")):
            return path, None, "gzip 或雜湊旁檔不處理"
        if any(name.startswith(prefix) for prefix in _SPECIAL_BACKUP_NAMES):
            return path, None, "ARCHIVE_INDEX 不處理"
        if name == "MERGE_CHANGELOG.jsonl":
            return path, None, "MERGE_CHANGELOG 不處理"
    protection_reason = _is_protected(runtime, path, protected_paths, registered_paths)
    if protection_reason:
        return path, None, protection_reason
    return path, actual_kind, None


_PATH_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_.-])/?[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)*(?![A-Za-z0-9_.-])"
)
_NAME_ONLY = "僅檔名、不擋："


def _reference_map(
    runtime: Runtime, paths: Iterable[Path]
) -> tuple[dict[str, tuple[str, ...]], str | None]:
    targets = {str(path): path for path in paths}
    if not targets:
        return {}, None
    # A missing index means no keeper can be proved registered; retain the
    # conservative basename rule. A malformed index must never relax it.
    originals: dict[str, set[Path]] = {}
    index_path = runtime.databases_root / "legacy" / "INDEX.json"
    if index_path.exists():
        try:
            payload: object = json.loads(index_path.read_text(encoding="utf-8"))
            if not isinstance(payload, dict):
                raise ValueError("INDEX 格式錯誤")
            index = cast(dict[str, object], payload)
            if not isinstance(index.get("original_path_lookup"), dict):
                raise ValueError("original_path_lookup 格式錯誤")
            lookup = cast(dict[str, object], index["original_path_lookup"])
            for original, raw_record in lookup.items():
                if not isinstance(raw_record, dict):
                    raise ValueError("INDEX 紀錄格式錯誤")
                keeper = cast(dict[str, object], raw_record).get("keeper_path")
                if not isinstance(keeper, str) or not Path(keeper).is_absolute():
                    raise ValueError("INDEX keeper_path 格式錯誤")
                if keeper in targets:
                    if not Path(original).is_absolute():
                        raise ValueError("INDEX 原始路徑格式錯誤")
                    originals.setdefault(keeper, set()).add(Path(original))
        except (OSError, UnicodeError, ValueError) as exc:
            return {}, f"legacy INDEX 無法可靠判讀：{exc}"

    pattern_to_targets: dict[str, set[str]] = {}
    for target, path in targets.items():
        for pattern in (path.name, str(path)):
            pattern_to_targets.setdefault(pattern, set()).add(target)
        if target in originals:
            pattern_to_targets.setdefault(path.parent.name, set()).add(target)
            for original in originals[target]:
                pattern_to_targets.setdefault(original.name, set()).add(target)
                pattern_to_targets.setdefault(str(original), set()).add(target)
    exact_paths: dict[str, set[str]] = {}
    for target, path in targets.items():
        for candidate in {path, *originals.get(target, set())}:
            variants = {str(candidate)}
            for root in (runtime.repo, runtime.databases_root):
                if candidate.is_relative_to(root):
                    variants.add(str(candidate.relative_to(root)))
            for variant in variants:
                if "/" in variant:
                    exact_paths.setdefault(variant, set()).add(target)
    source_root = runtime.reference_root or runtime.repo
    source_paths = [
        source_root / name
        for name in ("src", "tools", "config", "scripts", ".github")
        if (runtime.repo / name).exists()
    ]
    if runtime.database_locations_file.is_file():
        source_paths.append(runtime.database_locations_file)
    launch_agents = runtime.home / "Library" / "LaunchAgents"
    if launch_agents.is_dir():
        source_paths.extend(sorted(launch_agents.glob("*.plist")))
    if not source_paths:
        return {}, "沒有可檢查的引用來源"
    pattern_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            prefix="msa-cloud-reference-",
            suffix=".txt",
            delete=False,
        ) as pattern_stream:
            pattern_path = Path(pattern_stream.name)
            pattern_stream.write("\n".join(sorted(pattern_to_targets)) + "\n")
        command = [
            "rg",
            "--json",
            "--fixed-strings",
            "--line-number",
            "--hidden",
            "--no-ignore",
            "--text",
            "-f",
            str(pattern_path),
            *[str(path) for path in source_paths],
        ]
        result = _runner(runtime)(command, cwd=runtime.repo, timeout=1200)
    except OSError as exc:
        return {}, f"引用搜尋無法啟動：{exc}"
    finally:
        if pattern_path is not None:
            pattern_path.unlink(missing_ok=True)
    if result.returncode not in {0, 1}:
        detail = result.stderr.strip() or f"rg 結束碼 {result.returncode}"
        return {}, f"引用搜尋未完整完成：{detail}"
    found: dict[str, set[str]] = {}
    python_sources: set[Path] = set()

    def inspect_line(source: str, line_number: int, text: str) -> None:
        for exact, matching_targets in exact_paths.items():
            if exact in text and re.search(
                r"(?<![A-Za-z0-9_./-])" + re.escape(exact) + r"(?![A-Za-z0-9_./-])",
                text,
            ):
                for target in matching_targets:
                    found.setdefault(target, set()).add(f"{source}:{line_number}")
        tokens = _PATH_TOKEN.findall(text)
        token_set = set(tokens)
        for token in tokens:
            for target in pattern_to_targets.get(Path(token).name, set()):
                path = targets[target]
                if "/" in token:
                    candidate = Path(token)
                    resolved = (
                        {candidate.resolve(strict=False)}
                        if candidate.is_absolute()
                        else {
                            (runtime.repo / candidate).resolve(strict=False),
                            (runtime.databases_root / candidate).resolve(strict=False),
                        }
                    )
                    if not resolved.intersection(
                        {path.resolve(strict=False), *originals.get(target, set())}
                    ):
                        continue
                    detail = f"{source}:{line_number}"
                elif target in originals:
                    detail = _NAME_ONLY + f"{source}:{line_number}"
                else:
                    detail = f"{source}:{line_number}"
                found.setdefault(target, set()).add(detail)
        components = {part for token in token_set for part in token.split("/")}
        if "legacy" in components:
            for token in components:
                for target in pattern_to_targets.get(token, set()):
                    if target in originals and targets[target].parent.name == token:
                        found.setdefault(target, set()).add(f"{source}:{line_number}")

    for line in result.stdout.splitlines():
        try:
            event: object = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        event_dict = cast(dict[str, object], event)
        if event_dict.get("type") != "match":
            continue
        raw_data = event_dict.get("data")
        if not isinstance(raw_data, dict):
            continue
        data = cast(dict[str, object], raw_data)
        source_obj, lines_obj = data.get("path"), data.get("lines")
        source = (
            cast(dict[str, object], source_obj).get("text")
            if isinstance(source_obj, dict)
            else None
        )
        text = (
            cast(dict[str, object], lines_obj).get("text") if isinstance(lines_obj, dict) else None
        )
        if isinstance(lines_obj, dict) and not isinstance(text, str):
            encoded = cast(dict[str, object], lines_obj).get("bytes")
            if isinstance(encoded, str):
                try:
                    text = base64.b64decode(encoded, validate=True).decode(
                        "utf-8", errors="replace"
                    )
                except (ValueError, binascii.Error):
                    return {}, "引用搜尋回傳無法解碼的內容"
        number = data.get("line_number")
        if not isinstance(source, str) or not isinstance(text, str):
            return {}, "引用搜尋回傳無法判讀的命中"
        inspect_line(source, number if isinstance(number, int) else 0, text)
        if source.endswith(".py"):
            python_sources.add(Path(source))

    # Python implicitly concatenates adjacent literals, including across lines.
    # Inspect those combined values so a split original path cannot evade a guard.
    for source in python_sources:
        try:
            with tokenize.open(source) as stream:
                tokens = list(tokenize.generate_tokens(stream.readline))
            parts: list[str] = []
            start = 0
            for token in tokens:
                if token.type == tokenize.STRING:
                    try:
                        value: object = ast.literal_eval(token.string)
                    except (ValueError, SyntaxError):
                        value = None
                    if isinstance(value, str):
                        if not parts:
                            start = token.start[0]
                        parts.append(value)
                        continue
                if token.type in (tokenize.NL, tokenize.COMMENT):
                    continue
                if len(parts) > 1:
                    inspect_line(str(source), start, "".join(parts))
                parts = []
        except (OSError, UnicodeError, SyntaxError, tokenize.TokenError) as exc:
            return {}, f"Python 引用來源無法完整判讀：{source}: {exc}"
    return {target: tuple(sorted(items)) for target, items in found.items()}, None


def _open_identity(path: Path) -> OpenIdentity | None:
    try:
        info = path.lstat()
    except OSError:
        return None
    if not stat.S_ISREG(info.st_mode):
        return None
    return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns


def _parse_lsof_names(stdout: str) -> tuple[tuple[int, str | None, str], ...] | None:
    """Parse complete ``-F0pcfn`` rows, including lsof's single separator LF."""
    if not stdout:
        return None
    if "\r" in stdout or "\ufffd" in stdout:
        return None
    normalized = stdout.replace("\0\n", "\0")
    if not normalized.endswith("\0") or "\n" in normalized:
        return None
    fields = normalized[:-1].split("\0")
    rows: list[tuple[int, str | None, str]] = []
    pid: int | None = None
    command: str | None = None
    have_fd = False
    have_name = False
    for field in fields:
        if not field:
            return None
        key, value = field[0], field[1:]
        if key == "p":
            if pid is not None and (not have_fd or not have_name):
                return None
            if not value.isascii() or not value.isdecimal() or int(value) < 1:
                return None
            pid = int(value)
            command = None
            have_fd = False
            have_name = False
        elif key == "c":
            if pid is None or command is not None or have_fd or not value:
                return None
            if any(unicodedata.category(character) == "Cc" for character in value):
                return None
            command = value
        elif key == "f":
            if pid is None or not value or (have_fd and not have_name):
                return None
            have_fd = True
            have_name = False
        elif key == "n":
            if (
                pid is None
                or not have_fd
                or have_name
                or not value
                or not Path(value).is_absolute()
            ):
                return None
            if any(unicodedata.category(character) == "Cc" for character in value):
                return None
            rows.append((pid, command, value))
            have_name = True
        else:
            return None
    if pid is not None and (not have_fd or not have_name):
        return None
    return tuple(rows)


def _format_lsof_open_reason(records: Sequence[tuple[int, str | None, str]]) -> str:
    processes: dict[int, str | None] = {}
    for pid, command, _name in records:
        if pid not in processes or (processes[pid] is None and command is not None):
            processes[pid] = command
    labels = [
        f"PID {pid}（{command}）" if command is not None else f"PID {pid}"
        for pid, command in sorted(processes.items())
    ]
    return f"lsof 顯示目標檔案仍被開啟：{'、'.join(labels)}；等它結束後重跑"


def _unknown_open_observations(paths: Sequence[Path], reason: str) -> dict[str, OpenObservation]:
    return {str(path): OpenObservation("UNKNOWN", reason, _open_identity(path)) for path in paths}


def _open_reason(runtime: Runtime, path: Path) -> str | None:
    observations, error = _open_reasons(runtime, (path,))
    if error:
        return error
    observation = observations.get(str(path))
    if observation is None:
        return "lsof 未提供此檔案的檢查結果，狀態 UNKNOWN，不處理"
    return None if observation.state == "CLEAR" else observation.reason


def _open_reasons(
    runtime: Runtime, paths: Sequence[Path]
) -> tuple[dict[str, OpenObservation], str | None]:
    """Classify occupancy; no-match is clear only with independent exact coverage."""
    results = {
        str(path): OpenObservation(
            "UNKNOWN", "lsof 尚未提供完整占用證據，狀態 UNKNOWN，不處理", None
        )
        for path in paths
    }
    if not paths:
        return results, None
    lsof = runtime.lsof_executable or shutil.which("lsof")
    if lsof is None:
        reason = "找不到 lsof，無法確認檔案占用狀態，不處理"
        return _unknown_open_observations(paths, reason), reason
    for offset in range(0, len(paths), 256):
        batch = paths[offset : offset + 256]
        identities: dict[str, OpenIdentity] = {}
        for path in batch:
            identity = _open_identity(path)
            if identity is None:
                results[str(path)] = OpenObservation(
                    "UNKNOWN", "目標身分無法核實，lsof 狀態 UNKNOWN，不處理", None
                )
            else:
                identities[str(path)] = identity
        query_paths = tuple(path for path in batch if str(path) in identities)
        if not query_paths:
            continue
        command = [lsof, "-nP", "-F0pcfn", "--", *[str(path) for path in query_paths]]
        try:
            result = _runner(runtime)(command, cwd=runtime.repo, timeout=180)
        except (OSError, subprocess.TimeoutExpired) as exc:
            detail = f"lsof 無法完成查詢（{type(exc).__name__}），狀態 UNKNOWN，不處理"
            return _unknown_open_observations(paths, detail), None
        if result.args != command:
            detail = "lsof 查詢命令與預期不符，狀態 UNKNOWN，不處理"
            return _unknown_open_observations(paths, detail), None
        if result.stderr:
            detail = "lsof stderr 含警告或錯誤，結果不完整，狀態 UNKNOWN，不處理"
            return _unknown_open_observations(paths, detail), None
        try:
            output_bytes = result.stdout.encode("utf-8")
        except UnicodeError:
            detail = "lsof 輸出無法完整解碼，狀態 UNKNOWN，不處理"
            return _unknown_open_observations(paths, detail), None
        if len(output_bytes) > _MAX_LSOF_OUTPUT_BYTES:
            detail = "lsof 輸出超過安全上限，完整性 UNKNOWN，不處理"
            return _unknown_open_observations(paths, detail), None
        records = _parse_lsof_names(result.stdout)
        if result.returncode != 0 or records is None or not records:
            if result.returncode != 0:
                detail = f"lsof 無匹配或查詢錯誤（exit {result.returncode}），狀態 UNKNOWN，不處理"
            elif records is None:
                detail = "lsof 輸出格式無效或遭截斷，完整性 UNKNOWN，不處理"
            else:
                detail = "lsof exit 0 但沒有完整記錄，狀態 UNKNOWN，不處理"
            return _unknown_open_observations(paths, detail), None

        openers: dict[str, dict[int, str | None]] = {}
        for pid, process_name, name in records:
            if name in identities:
                matched = {name}
            else:
                try:
                    alias_info = Path(name).stat()
                except OSError:
                    detail = "lsof 列出無法核對身分的路徑，狀態 UNKNOWN，不處理"
                    return _unknown_open_observations(paths, detail), None
                alias_identity = alias_info.st_dev, alias_info.st_ino
                matched = {
                    target
                    for target, identity in identities.items()
                    if identity[0] == alias_identity[0] and identity[1] == alias_identity[1]
                }
                if not matched:
                    detail = "lsof 列出與查詢目標無法比對的路徑，狀態 UNKNOWN，不處理"
                    return _unknown_open_observations(paths, detail), None
            for target in matched:
                processes = openers.setdefault(target, {})
                if pid not in processes or (
                    processes[pid] is None and process_name is not None
                ):
                    processes[pid] = process_name

        opened = set(openers)
        for path in query_paths:
            key = str(path)
            after = _open_identity(path)
            if after != identities[key]:
                detail = "lsof 查詢期間目標身分或狀態改變，狀態 UNKNOWN，不處理"
                results[key] = OpenObservation("UNKNOWN", detail, after)
            elif key in opened:
                records_for_path = [
                    (pid, process_name, key)
                    for pid, process_name in sorted(openers[key].items())
                ]
                results[key] = OpenObservation(
                    "OPEN", _format_lsof_open_reason(records_for_path), after
                )

        unmatched = tuple(path for path in query_paths if str(path) not in opened)
        if not unmatched:
            continue
        proof = None
        if runtime.open_coverage_probe is not None:
            try:
                proof = runtime.open_coverage_probe(lsof, query_paths, command, result, identities)
            except (OSError, RuntimeError, ValueError):
                proof = None
        valid_proof = proof is not None and proof.validates(
            lsof, query_paths, command, result, identities
        )
        for path in unmatched:
            key = str(path)
            observation = results[key]
            if observation.reason.startswith("lsof 查詢期間目標身分或狀態改變"):
                continue
            if valid_proof:
                results[key] = OpenObservation(
                    "CLEAR", "占用檢查有完整精確涵蓋證據", identities[key]
                )
            else:
                results[key] = OpenObservation(
                    "UNKNOWN",
                    "lsof 未命中不能證明檔案未開啟；缺少獨立完整涵蓋證據，狀態 UNKNOWN，不處理",
                    identities[key],
                )
    return results, None


def _retained_clone_paths(runtime: Runtime) -> tuple[set[Path], str | None]:
    backup_runtime = msa_backup_retention.Runtime(
        root=runtime.repo,
        private_size=lambda _path: 0,
        open_check=lambda path: _open_reason(runtime, path),
        freshness=lambda _args: 0,
        free_bytes=lambda path: shutil.disk_usage(path).free,
        now=lambda: datetime.now(UTC),
    )
    try:
        plan = msa_backup_retention.build_plan(backup_runtime, keep=1)
    except msa_backup_retention.RetentionError as exc:
        return set(), str(exc)
    if any(
        row.action == "SKIP" and "lsof" in row.reason and "UNKNOWN" in row.reason
        for row in plan.rows
    ):
        return set(), "無法確認 msa_merge clone 的完整程序占用狀態"
    return {row.path.resolve(strict=False) for row in plan.kept}, None


def _file_sha_and_signature(
    path: Path,
) -> tuple[str | None, tuple[int, int, int, int] | None, str | None]:
    descriptor: int | None = None
    try:
        no_follow = getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, os.O_RDONLY | no_follow)
        with os.fdopen(descriptor, "rb") as stream:
            descriptor = None
            before = os.fstat(stream.fileno())
            if not stat.S_ISREG(before.st_mode):
                return None, None, "目標不是一般檔案"
            digest = hashlib.sha256()
            while chunk := stream.read(4 * 1024 * 1024):
                digest.update(chunk)
            after = os.fstat(stream.fileno())
            actual_sha = digest.hexdigest()
    except OSError as exc:
        return None, None, f"無法讀取檔案或雜湊：{exc}"
    finally:
        if descriptor is not None:
            os.close(descriptor)
    try:
        path_info = path.lstat()
    except OSError as exc:
        return None, None, f"無法讀取檔案狀態：{exc}"
    if stat.S_ISLNK(path_info.st_mode):
        return None, None, "目標在雜湊期間變成符號連結"
    signature_before = (before.st_dev, before.st_ino, before.st_size, before.st_mtime_ns)
    signature_after = (after.st_dev, after.st_ino, after.st_size, after.st_mtime_ns)
    signature_path = (
        path_info.st_dev,
        path_info.st_ino,
        path_info.st_size,
        path_info.st_mtime_ns,
    )
    if signature_before != signature_after or signature_after != signature_path:
        return None, None, "雜湊期間檔案有變動"
    return actual_sha, signature_after, None


def _wal_shm_reason(path: Path) -> str | None:
    for suffix, label in (("-wal", "WAL"), ("-shm", "SHM")):
        sibling = Path(f"{path}{suffix}")
        try:
            if sibling.exists() and sibling.stat().st_size > 0:
                return f"相鄰 {label} 檔非空"
        except OSError as exc:
            return f"無法檢查相鄰 {label} 檔：{exc}"
    return None


def _format_size(value: int | None) -> str:
    if value is None:
        return "未知"
    if value >= 1024**3:
        return f"{value / (1024**3):.2f} GiB"
    if value >= 1024**2:
        return f"{value / (1024**2):.1f} MiB"
    return f"{value} B"


def _prepare_environment(
    runtime: Runtime,
    rows: Sequence[dict[str, object]],
) -> tuple[
    set[Path],
    set[Path],
    set[Path],
    dict[str, tuple[str, ...]],
    dict[tuple[str, str | None], CloudBatch],
    tuple[str, ...],
]:
    protected, protected_error = _read_protected_paths(runtime)
    registered, registry_error = _read_registered_paths(runtime)
    errors: list[str] = []
    if protected_error:
        errors.append(protected_error)
    if registry_error:
        errors.append(registry_error)
    backup_rows = [
        row for row in rows if row.get("kind") == "backups" and isinstance(row.get("path"), str)
    ]
    retained: set[Path] = set()
    if backup_rows:
        retained, retention_error = _retained_clone_paths(runtime)
        if retention_error:
            errors.append(f"無法確認最新 msa_merge clone：{retention_error}")
    reference_paths = [
        Path(cast(str, row["path"]))
        for row in rows
        if isinstance(row.get("path"), str) and Path(str(row["path"])).is_absolute()
    ]
    references, reference_error = _reference_map(runtime, reference_paths)
    if reference_error:
        errors.append(reference_error)
    return (
        protected,
        registered,
        retained,
        references,
        {},
        tuple(errors),
    )


def _assess(
    runtime: Runtime,
    record: dict[str, object],
    category: str,
    protected_paths: set[Path],
    registered_paths: set[Path],
    retained_clones: set[Path],
    references: dict[str, tuple[str, ...]],
    cloud_cache: dict[tuple[str, str | None], CloudBatch],
    environment_errors: tuple[str, ...],
    *,
    open_observations: Mapping[str, OpenObservation] | None = None,
    refresh_cloud: bool = False,
) -> Decision:
    raw_path = record.get("path")
    target = raw_path if isinstance(raw_path, str) else "(缺少路徑)"
    kind = record.get("kind")
    path, actual_kind, path_error = _path_safety(runtime, record, protected_paths, registered_paths)
    logical_bytes: int | None = None
    private_bytes: int | None = None
    signature: tuple[int, int, int, int] | None = None
    if path is not None:
        try:
            info = path.stat()
            if stat.S_ISREG(info.st_mode):
                logical_bytes = info.st_size
                try:
                    private_bytes = runtime.private_size(path)
                except (OSError, RuntimeError):
                    private_bytes = None
        except OSError:
            pass
    if path_error:
        return Decision(False, target, path, "none", path_error, logical_bytes, private_bytes)
    if _category_for_record(record) != category:
        return Decision(
            False,
            target,
            path,
            "none",
            "證據類別與本次選取類別不同",
            logical_bytes,
            private_bytes,
        )
    if environment_errors:
        return Decision(
            False,
            target,
            path,
            "none",
            "安全檢查資料不完整：" + "；".join(environment_errors),
            logical_bytes,
            private_bytes,
        )
    if path is None or actual_kind is None:
        return Decision(
            False,
            target,
            path,
            "none",
            "無法確認允許路徑",
            logical_bytes,
            private_bytes,
        )
    if path.resolve(strict=False) in retained_clones:
        return Decision(
            False,
            target,
            path,
            "none",
            "tools/msa_backup_retention.py 預覽保留的最新 msa_merge APFS clone",
            logical_bytes,
            private_bytes,
        )
    if record.get("active") is True:
        return Decision(
            False,
            target,
            path,
            "none",
            "DL1 證據標記為 ACTIVE",
            logical_bytes,
            private_bytes,
        )
    if record.get("referenced") is True:
        return Decision(
            False,
            target,
            path,
            "none",
            "DL1 證據標記為有引用",
            logical_bytes,
            private_bytes,
        )
    refs = tuple(ref for ref in references.get(str(path), ()) if not ref.startswith(_NAME_ONLY))
    if refs:
        return Decision(
            False,
            target,
            path,
            "none",
            "引用搜尋命中：" + "、".join(refs[:4]),
            logical_bytes,
            private_bytes,
        )
    actual_sha, signature, hash_error = _file_sha_and_signature(path)
    if hash_error or actual_sha is None:
        return Decision(
            False,
            target,
            path,
            "none",
            hash_error or "無法取得 SHA-256",
            logical_bytes,
            private_bytes,
        )
    expected_sha = record.get("sha256")
    if not isinstance(expected_sha, str) or not _SHA256_RE.fullmatch(expected_sha.lower()):
        return Decision(
            False,
            target,
            path,
            "none",
            "證據沒有有效 SHA-256",
            logical_bytes,
            private_bytes,
        )
    if actual_sha != expected_sha.lower():
        return Decision(
            False,
            target,
            path,
            "none",
            "本機 SHA-256 與證據不同",
            logical_bytes,
            private_bytes,
        )
    record_relative = record.get("relative_path")
    relative_path = (
        str(record_relative)
        if isinstance(record_relative, str)
        else str(path.relative_to(runtime.databases_root))
    )
    try:
        actual_relative = str(path.relative_to(runtime.databases_root))
    except ValueError:
        return Decision(
            False,
            target,
            path,
            "none",
            "路徑不在 data/databases/ 底下",
            logical_bytes,
            private_bytes,
        )
    if relative_path != actual_relative:
        return Decision(
            False,
            target,
            path,
            "none",
            "證據 relative_path 與實際路徑不同",
            logical_bytes,
            private_bytes,
        )
    if kind != actual_kind:
        return Decision(
            False,
            target,
            path,
            "none",
            "證據 kind 與實際路徑不同",
            logical_bytes,
            private_bytes,
        )
    if record.get("sha256_error"):
        return Decision(
            False,
            target,
            path,
            "none",
            "DL1 SHA-256 掃描有錯誤",
            logical_bytes,
            private_bytes,
        )
    wal_reason = _wal_shm_reason(path)
    if wal_reason:
        return Decision(False, target, path, "none", wal_reason, logical_bytes, private_bytes)
    if open_observations is None:
        open_observations, _open_error = _open_reasons(runtime, (path,))
    observation = open_observations.get(str(path))
    if observation is None:
        return Decision(
            False,
            target,
            path,
            "none",
            "lsof 未提供此檔案的占用證據，狀態 UNKNOWN，不處理",
            logical_bytes,
            private_bytes,
        )
    if observation.state != "CLEAR":
        return Decision(
            False,
            target,
            path,
            "none",
            observation.reason,
            logical_bytes,
            private_bytes,
        )
    if signature is None or observation.identity != signature:
        return Decision(
            False,
            target,
            path,
            "none",
            "lsof 完整涵蓋證據與檔案快照身分不一致，狀態 UNKNOWN，不處理",
            logical_bytes,
            private_bytes,
        )
    cloud, cloud_error = _cloud_for_record(
        runtime,
        record,
        relative_path,
        actual_sha,
        cloud_cache,
        refresh=refresh_cloud,
    )
    if cloud is None:
        return Decision(
            False,
            target,
            path,
            "none",
            cloud_error or "雲端核對未通過",
            logical_bytes,
            private_bytes,
            relative_path,
            actual_sha,
            None,
            signature,
        )
    return Decision(
        True,
        target,
        path,
        "trash_file",
        f"SHA-256、雲端 RAW/ZST、引用、lsof、WAL/SHM 均通過（{cloud.batch}）",
        logical_bytes,
        private_bytes,
        relative_path,
        actual_sha,
        cloud,
        signature,
    )


def build_plan(runtime: Runtime, evidence_path: Path, category: str) -> Plan:
    if category not in {"可回收", "需先上雲"}:
        raise ValueError("category 必須是「可回收」或「需先上雲」")
    rows, signature = _selected_rows(evidence_path, category)
    (
        protected,
        registered,
        retained,
        references,
        cache,
        environment_errors,
    ) = _prepare_environment(runtime, rows)
    preview_paths = [
        Path(str(row["path"]))
        for row in rows
        if isinstance(row.get("path"), str) and Path(str(row["path"])).is_absolute()
    ]
    open_observations, lsof_error = _open_reasons(runtime, preview_paths)
    if lsof_error:
        environment_errors = (*environment_errors, lsof_error)
    decisions = tuple(
        _assess(
            runtime,
            row,
            category,
            protected,
            registered,
            retained,
            references,
            cache,
            environment_errors,
            open_observations=open_observations,
        )
        for row in rows
    )
    return Plan(
        category,
        evidence_path,
        signature,
        tuple(rows),
        decisions,
        references,
        environment_errors,
    )


def _print_plan(plan: Plan, output: TextIO) -> tuple[int, int]:
    for decision in plan.decisions:
        state = "允許" if decision.allowed else "擋下"
        cloud = f"；雲端 {decision.cloud.batch}" if decision.cloud else ""
        output.write(
            f"[{state}] {decision.target}；邏輯 {_format_size(decision.logical_bytes)}；"
            f"APFS 私有 {_format_size(decision.private_bytes)}；"
            f"{decision.reason}{cloud}\n"
        )
        for detail in plan.reference_details.get(decision.target, ()):
            if detail.startswith(_NAME_ONLY):
                output.write(f"  {detail}\n")
    allowed = [decision for decision in plan.decisions if decision.allowed]
    blocked = len(plan.decisions) - len(allowed)
    logical_total = sum(decision.logical_bytes or 0 for decision in allowed)
    private_values = [decision.private_bytes for decision in allowed]
    private_total = (
        None
        if any(value is None for value in private_values)
        else sum(cast(int, value) for value in private_values)
    )
    output.write(
        f"批次摘要：類別 {plan.category}，總數 {len(plan.decisions)}，允許 {len(allowed)}，"
        f"擋下 {blocked}，允許項邏輯大小 {_format_size(logical_total)}，"
        f"允許項 APFS 私有大小 {_format_size(private_total)}\n"
    )
    output.write("移到 Trash 後空間可能尚未釋放；目前只是預覽。\n")
    output.flush()
    return len(allowed), blocked


def _append_log(
    runtime: Runtime,
    decision: Decision,
    result: str,
    *,
    detail: str | None = None,
) -> None:
    record: dict[str, object] = {
        "timestamp": runtime.now().astimezone(UTC).isoformat(),
        "target": decision.target,
        "result": result,
        "action": decision.action,
        "reason": decision.reason,
        "size_bytes": decision.logical_bytes,
        "private_size_bytes": decision.private_bytes,
        "sha256": decision.evidence_sha256,
        "cloud": decision.cloud.as_dict() if decision.cloud else None,
    }
    if detail:
        record["detail"] = detail
    normalized = _json_roundtrip(record)
    if not isinstance(normalized, dict):
        raise OSError("無法正規化 JSONL 紀錄")
    runtime.log_root.mkdir(parents=True, exist_ok=True)
    if runtime.log_root.is_symlink() or not runtime.log_root.is_dir():
        raise OSError(f"紀錄目錄不是一般目錄：{runtime.log_root}")
    no_follow = getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(
        runtime.log_file,
        os.O_CREAT | os.O_APPEND | os.O_WRONLY | no_follow,
        0o600,
    )
    with os.fdopen(descriptor, "a", encoding="utf-8") as stream:
        stream.write(json.dumps(normalized, ensure_ascii=False, sort_keys=True) + "\n")
        stream.flush()


def _acquire_execute_lock(runtime: Runtime) -> int | None:
    try:
        runtime.log_root.mkdir(parents=True, exist_ok=True)
        if runtime.log_root.is_symlink() or not runtime.log_root.is_dir():
            return None
        descriptor = os.open(
            runtime.execute_lock,
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600,
        )
    except FileExistsError:
        return None
    except OSError:
        return None
    try:
        os.write(descriptor, f"{os.getpid()}\n".encode("ascii"))
    except OSError:
        os.close(descriptor)
        runtime.execute_lock.unlink(missing_ok=True)
        return None
    os.close(descriptor)
    return descriptor


def _release_execute_lock(runtime: Runtime) -> None:
    runtime.execute_lock.unlink(missing_ok=True)


def _restore_command(runtime: Runtime, decision: Decision) -> str | None:
    cloud = decision.cloud
    if cloud is None or decision.path is None or decision.evidence_sha256 is None:
        return None
    source = shlex.quote(_remote_path(cloud.batch, cloud.object_path))
    rclone_args = f"rclone cat {source}"
    if cloud.root_id:
        rclone_args += " --drive-root-folder-id " + shlex.quote(cloud.root_id)
    destination = str(decision.path)
    temporary = str(decision.path.with_name(f".{decision.path.name}.restore-{uuid.uuid4().hex}"))
    parts = [f"mkdir -p {shlex.quote(str(decision.path.parent))}"]
    parts.append(f"test ! -e {shlex.quote(destination)}")
    if cloud.member_path:
        restore_stream = f"{rclone_args} | zstd -dc | tar -xOf - {shlex.quote(cloud.member_path)}"
    elif cloud.compressed:
        restore_stream = f"{rclone_args} | zstd -dc"
    else:
        restore_stream = rclone_args
    parts.append(f"{restore_stream} > {shlex.quote(temporary)}")
    parts.append(
        f"printf '%s  %s\\n' {shlex.quote(decision.evidence_sha256)} "
        f"{shlex.quote(temporary)} | shasum -a 256 -c -"
    )
    parts.append(f"mv {shlex.quote(temporary)} {shlex.quote(destination)}")
    return "set -o pipefail\n" + " && \\\n".join(parts)


def _write_receipt(
    runtime: Runtime,
    decisions: Sequence[Decision],
    results: dict[str, tuple[str, str]],
) -> Path:
    timestamp = runtime.now().astimezone(UTC).strftime("%Y%m%dT%H%M%SZ")
    receipt_path = runtime.log_root / f"cloud_verified_delete_{timestamp}.json"
    if receipt_path.exists():
        suffix = uuid.uuid4().hex[:8]
        receipt_path = runtime.log_root / f"cloud_verified_delete_{timestamp}_{suffix}.json"
    rows: list[dict[str, object]] = []
    for decision in decisions:
        result, detail = results.get(decision.target, ("NOT_MOVED", ""))
        rows.append(
            {
                "path": decision.target,
                "result": result,
                "detail": detail,
                "logical_bytes": decision.logical_bytes,
                "private_bytes": decision.private_bytes,
                "sha256": decision.evidence_sha256,
                "cloud": decision.cloud.as_dict() if decision.cloud else None,
                "restore_command": _restore_command(runtime, decision),
            }
        )
    value: dict[str, object] = {
        "time_utc": runtime.now().astimezone(UTC).isoformat(),
        "tool": TOOL_NAME,
        "confirmation_timeout_seconds": CONFIRMATION_TIMEOUT_SECONDS,
        "items": rows,
    }
    normalized = _json_roundtrip(value)
    if not isinstance(normalized, dict):
        raise OSError("無法正規化還原收據")
    runtime.log_root.mkdir(parents=True, exist_ok=True)
    temporary = receipt_path.with_name(f".{receipt_path.name}.{uuid.uuid4().hex}.tmp")
    temporary.write_text(
        json.dumps(normalized, ensure_ascii=False, sort_keys=True, indent=2) + "\n",
        encoding="utf-8",
    )
    os.replace(temporary, receipt_path)
    return receipt_path


def _move_to_trash(
    runtime: Runtime,
    decision: Decision,
    open_observation: OpenObservation,
) -> str:
    if decision.path is None or not decision.allowed:
        raise OSError("目標沒有通過安全檢查")
    if decision.stat_signature is None:
        raise OSError("缺少檔案狀態快照")
    if open_observation.state != "CLEAR":
        raise OSError(f"移動前占用狀態未證明安全：{open_observation.reason}")
    if open_observation.identity != decision.stat_signature:
        raise OSError("移動前占用證據與候選檔案身分不同")
    try:
        info = decision.path.lstat()
    except OSError as exc:
        raise OSError(f"移動前無法重新讀取檔案：{exc}") from exc
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        raise OSError("移動前目標不再是一般檔案")
    current = (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns)
    if current != decision.stat_signature:
        raise OSError("最後檢查後檔案有變動")
    runtime.trash.mkdir(parents=True, exist_ok=True)
    if runtime.trash.is_symlink() or not runtime.trash.is_dir():
        raise OSError(f"Trash 不是安全的目錄：{runtime.trash}")
    destination = runtime.trash / f"{decision.path.name}.msa-delete-{uuid.uuid4().hex}"
    shutil.move(str(decision.path), str(destination))
    if os.path.lexists(decision.path) or not os.path.lexists(destination):
        raise OSError("移動結果未通過來源不存在、Trash 目的存在的讀回檢查")
    return str(destination)


def _execute(
    runtime: Runtime,
    plan: Plan,
    input_stream: TextIO,
    output: TextIO,
) -> int:
    if not _is_interactive(input_stream):
        for decision in plan.decisions:
            _append_log(runtime, decision, "BLOCKED")
        output.write("--execute 拒絕：stdin 不是互動終端，無法確認。\n")
        return 1
    output.write("請輸入一次小寫 y 確認執行：")
    output.flush()
    confirmation = _read_confirmation(input_stream)
    if confirmation is None:
        for decision in plan.decisions:
            result = "CONFIRMATION_TIMED_OUT" if decision.allowed else "BLOCKED"
            _append_log(runtime, decision, result)
        output.write(f"\n確認逾時（{CONFIRMATION_TIMEOUT_SECONDS} 秒）；沒有移動檔案。\n")
        return 1
    if confirmation.strip() != "y":
        for decision in plan.decisions:
            result = "CONFIRMATION_DECLINED" if decision.allowed else "BLOCKED"
            _append_log(runtime, decision, result)
        output.write("未輸入小寫 y；沒有移動檔案。\n")
        return 1

    current_rows, current_signature = _selected_rows(plan.evidence_path, plan.category)
    if current_signature != plan.evidence_signature:
        for decision in plan.decisions:
            result = "BLOCKED_ON_RECHECK" if decision.allowed else "BLOCKED"
            _append_log(runtime, decision, result, detail="證據檔在確認前後有變動")
        output.write("證據檔在確認前後有變動；整批取消。\n")
        return 1
    current_by_path = {
        str(row.get("path")): row for row in current_rows if isinstance(row.get("path"), str)
    }
    (
        protected,
        registered,
        retained,
        references,
        cloud_cache,
        environment_errors,
    ) = _prepare_environment(runtime, current_rows)
    preview_paths = [
        Path(str(row["path"]))
        for row in current_rows
        if isinstance(row.get("path"), str) and Path(str(row["path"])).is_absolute()
    ]
    open_observations, lsof_error = _open_reasons(runtime, preview_paths)
    if lsof_error:
        environment_errors = (*environment_errors, lsof_error)
    results: dict[str, tuple[str, str]] = {}
    moved = 0
    initial_by_target = {decision.target: decision for decision in plan.decisions}
    remaining_paths = list(preview_paths)
    for initial in plan.decisions:
        if not initial.allowed:
            results[initial.target] = ("BLOCKED", initial.reason)
            _append_log(runtime, initial, "BLOCKED")
            continue
        current_record = current_by_path.get(initial.target)
        if current_record is None:
            blocked = Decision(
                False,
                initial.target,
                initial.path,
                "none",
                "確認後證據缺少此檔案",
                initial.logical_bytes,
                initial.private_bytes,
            )
        else:
            blocked = _assess(
                runtime,
                current_record,
                plan.category,
                protected,
                registered,
                retained,
                references,
                cloud_cache,
                environment_errors,
                open_observations=open_observations,
            )
        if not blocked.allowed:
            results[initial.target] = ("BLOCKED_ON_RECHECK", blocked.reason)
            output.write(f"[重驗擋下] {initial.target}；{blocked.reason}\n")
            _append_log(runtime, blocked, "BLOCKED_ON_RECHECK")
            continue
        fresh_observations, fresh_lsof_error = _open_reasons(runtime, remaining_paths)
        fresh_observation = fresh_observations.get(str(blocked.path))
        if (
            fresh_lsof_error
            or fresh_observation is None
            or fresh_observation.state != "CLEAR"
            or fresh_observation.identity != blocked.stat_signature
        ):
            reason = fresh_lsof_error or (
                fresh_observation.reason
                if fresh_observation is not None
                else "移動前缺少占用檢查結果，狀態 UNKNOWN，不處理"
            )
            results[initial.target] = ("BLOCKED_ON_RECHECK", reason)
            output.write(f"[移動前占用重驗擋下] {initial.target}；{reason}\n")
            _append_log(runtime, blocked, "BLOCKED_ON_RECHECK", detail=reason)
            continue
        try:
            destination = _move_to_trash(runtime, blocked, fresh_observation)
        except (OSError, shutil.Error) as exc:
            results[initial.target] = ("EXECUTION_FAILED", str(exc))
            _append_log(runtime, blocked, "EXECUTION_FAILED", detail=str(exc))
            output.write(f"[移動失敗] {initial.target}；{exc}\n")
            continue
        moved += 1
        if blocked.path is not None:
            remaining_paths = [path for path in remaining_paths if path != blocked.path]
        results[initial.target] = ("MOVED_TO_TRASH", destination)
        _append_log(runtime, blocked, "MOVED_TO_TRASH", detail=destination)
        output.write(f"[已移到 Trash] {initial.target} -> {destination}\n")
    if moved:
        receipt = _write_receipt(runtime, list(initial_by_target.values()), results)
        output.write(f"還原收據：{receipt}\n")
    output.write(f"執行摘要：移到 Trash {moved} 檔，未移動 {len(plan.decisions) - moved} 檔。\n")
    output.flush()
    return 0 if moved > 0 else 1


def main(
    argv: Sequence[str] | None = None,
    *,
    runtime: Runtime | None = None,
    input_stream: TextIO | None = None,
    output: TextIO | None = None,
) -> int:
    parser = argparse.ArgumentParser(description="核對雲端副本後預覽或移動 database 檔案至 Trash")
    parser.add_argument(
        "--evidence",
        type=Path,
        required=True,
        help="DL1 或更新後的 file_evidence.jsonl",
    )
    parser.add_argument("--category", choices=("可回收", "需先上雲"), required=True)
    parser.add_argument("--repo", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--reference-root", type=Path, help=argparse.SUPPRESS)
    parser.add_argument("--execute", action="store_true", help="顯示摘要並等待一次小寫 y")
    args = parser.parse_args(argv)
    active_runtime = runtime or default_runtime(args.repo, args.reference_root)
    input_value = input_stream or sys.stdin
    output_value = output or sys.stdout
    lock_owned = False
    if args.execute:
        lock = _acquire_execute_lock(active_runtime)
        if lock is None:
            output_value.write("另一個 --execute 正在執行，或鎖目錄不可用；本次立即停止。\n")
            output_value.flush()
            return 1
        lock_owned = True
    try:
        plan = build_plan(active_runtime, args.evidence, args.category)
        allowed, blocked = _print_plan(plan, output_value)
        if not args.execute:
            try:
                for decision in plan.decisions:
                    _append_log(
                        active_runtime,
                        decision,
                        "PREVIEW_ONLY" if decision.allowed else "BLOCKED",
                    )
            except OSError as exc:
                output_value.write(f"無法寫入 msa_delete.jsonl：{exc}\n")
                return 2
            return 0 if blocked == 0 or allowed > 0 else 1
        if allowed == 0:
            for decision in plan.decisions:
                _append_log(active_runtime, decision, "BLOCKED")
            output_value.write("沒有允許項目可執行。\n")
            return 1
        return _execute(active_runtime, plan, input_value, output_value)
    except (OSError, ValueError, msa_backup_retention.RetentionError) as exc:
        output_value.write(f"{TOOL_NAME} 停止：{exc}\n")
        output_value.flush()
        return 2
    finally:
        if lock_owned:
            _release_execute_lock(active_runtime)


if __name__ == "__main__":
    raise SystemExit(main())
