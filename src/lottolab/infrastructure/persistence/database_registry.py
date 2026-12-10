"""Auditable database registry operations with explicit paths for safe testing."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast

REGISTRY_FILENAME = "database-locations.json"
CHANGELOG_FILENAME = "REGISTRY_CHANGELOG.jsonl"
LEASE_FILENAME = "database-locations.json.lease.json"
MODULE_NAME = "lottolab.infrastructure.persistence.database_registry"

VERIFY_EXIT_CODES = {
    "OK": 0,
    "UNRECORDED_CHANGE": 2,
    "NO_CHANGELOG": 3,
    "BROKEN_CHAIN": 4,
    "WAITING_ON_LEASE": 75,
}
_SHA256_PATTERN = re.compile(r"^[0-9a-f]{64}$")
_READ_DATABASE_KEY_PATTERN = re.compile(r"^LOTTOLAB_[A-Z0-9_]+_DB$")


class RegistryError(Exception):
    """A rejected registry operation with a stable machine-readable status."""

    def __init__(self, message: str, *, status: str = "ERROR", exit_code: int = 1) -> None:
        super().__init__(message)
        self.status = status
        self.exit_code = exit_code


@dataclass(frozen=True)
class VerificationResult:
    """Read-only verification outcome and the hashes that were compared."""

    status: str
    registry_sha256: str | None
    changelog_after_sha256: str | None
    task_id: str | None
    detail: str | None = None

    @property
    def exit_code(self) -> int:
        """CLI exit code for this status."""
        return VERIFY_EXIT_CODES[self.status]


@dataclass(frozen=True)
class OperationResult:
    """Summary of a completed registry write."""

    operation: str
    before_sha256: str
    after_sha256: str
    task_id: str | None
    entries_written: int = 1
    added_tables: tuple[str, ...] = ()


@dataclass(frozen=True)
class _ParsedChangelog:
    rows: tuple[dict[str, object], ...]
    status: str
    detail: str | None = None


@dataclass(frozen=True)
class _DatabaseInspection:
    path: Path
    size_bytes: int
    sha256: str
    tables: frozenset[str]
    signature: tuple[int, int, int, int]


def database_directory(project_root: Path) -> Path:
    """Return the database directory for an explicitly selected project root."""
    return project_root / "data" / "databases"


def registry_path(project_root: Path) -> Path:
    """Return the registry path for an explicitly selected project root."""
    return database_directory(project_root) / REGISTRY_FILENAME


def changelog_path(project_root: Path) -> Path:
    """Return the changelog path for an explicitly selected project root."""
    return database_directory(project_root) / CHANGELOG_FILENAME


def verify_registry(project_root: Path) -> VerificationResult:
    """Compare the registry hash to the last valid changelog entry without writing."""
    data_directory = project_root / "data"
    directory = database_directory(project_root)
    registry = directory / REGISTRY_FILENAME
    changelog = directory / CHANGELOG_FILENAME
    _reject_symlink(project_root, "project root")
    _reject_symlink(data_directory, "data directory")
    _reject_symlink(directory, "database directory")
    _reject_symlink(registry, "registry")
    _reject_symlink(changelog, "changelog")

    try:
        registry_bytes = registry.read_bytes()
    except OSError as exc:
        raise RegistryError(f"cannot read registry {registry}: {exc}") from exc
    registry_hash = hashlib.sha256(registry_bytes).hexdigest()

    try:
        changelog_bytes = changelog.read_bytes()
    except FileNotFoundError:
        return VerificationResult("NO_CHANGELOG", registry_hash, None, None, "changelog is absent")
    except OSError as exc:
        raise RegistryError(f"cannot read changelog {changelog}: {exc}") from exc

    if not changelog_bytes:
        return VerificationResult("NO_CHANGELOG", registry_hash, None, None, "changelog is empty")

    parsed = _parse_changelog(changelog_bytes)
    if parsed.status == "BROKEN_CHAIN":
        last = parsed.rows[-1] if parsed.rows else {}
        after = _string_field(last, "after_sha256")
        task_id = _string_field(last, "task_id")
        return VerificationResult(
            "BROKEN_CHAIN",
            registry_hash,
            after,
            task_id,
            parsed.detail,
        )

    last = parsed.rows[-1]
    after_hash = _string_field(last, "after_sha256")
    task_id = _string_field(last, "task_id")
    if after_hash != registry_hash:
        return VerificationResult(
            "UNRECORDED_CHANGE",
            registry_hash,
            after_hash,
            task_id,
            "registry hash does not match the last changelog after_sha256",
        )
    return VerificationResult("OK", registry_hash, after_hash, task_id)


def add_writable(
    project_root: Path,
    database_filename: str,
    *,
    task_id: str | None = None,
    repository_root: Path | None = None,
) -> OperationResult:
    """Add a database after an interactive terminal confirmation."""
    return _change_writable(
        project_root,
        database_filename,
        operation="add",
        task_id=task_id,
        repository_root=repository_root,
    )


def remove_writable(
    project_root: Path,
    database_filename: str,
    *,
    task_id: str | None = None,
    repository_root: Path | None = None,
) -> OperationResult:
    """Remove a database after an interactive terminal confirmation."""
    return _change_writable(
        project_root,
        database_filename,
        operation="remove",
        task_id=task_id,
        repository_root=repository_root,
    )


def install_read(
    project_root: Path,
    key: str,
    source_file: Path,
    *,
    task_id: str | None = None,
    repository_root: Path | None = None,
) -> OperationResult:
    """Install a validated database file and switch an existing read binding."""
    _validate_optional_task_id(task_id)
    registry = registry_path(project_root)
    original = _read_registry(registry)
    read_databases = _read_database_mapping(original)
    old_filename = _read_database_filename(read_databases, key)
    old_path = _database_file_path(project_root, old_filename)
    source_path = _prepare_install_source(project_root, source_file)
    old_info = _inspect_database(old_path)
    source_info = _inspect_database(source_path)
    if old_info.sha256 == source_info.sha256:
        raise RegistryError(
            f"read_databases key {key} is already bound to {old_filename} "
            f"with sha256 {old_info.sha256}; no changes were made.",
            status="ALREADY_INSTALLED",
            exit_code=0,
        )
    added_tables = _require_same_tables(old_info, source_info)
    _require_install_space(database_directory(project_root), source_info.size_bytes)
    new_filename = _new_read_database_filename(
        key, source_path, source_info.sha256, database_directory(project_root)
    )
    return _change_read_binding(
        project_root,
        key,
        old_filename,
        new_filename,
        old_info,
        source_info,
        preview_registry=original,
        task_id=task_id,
        repository_root=repository_root,
        copy_source=source_path,
        added_tables=added_tables,
    )


def add_read(
    project_root: Path,
    key: str,
    source_file: Path,
    *,
    task_id: str | None = None,
    repository_root: Path | None = None,
) -> OperationResult:
    """Add a validated database under a new read binding after confirmation."""
    _validate_optional_task_id(task_id)
    _validate_read_database_key(key)
    original = _read_registry(registry_path(project_root))
    read_databases = _read_database_mapping(original)
    if key in read_databases:
        raise RegistryError(
            f"read_databases key already exists: {key}; use install-read to replace it",
            status="READ_KEY_EXISTS",
        )
    source_path = _prepare_install_source(project_root, source_file)
    source_info = _inspect_database(source_path)
    directory = database_directory(project_root)
    _require_install_space(directory, source_info.size_bytes)
    new_filename = _new_read_database_filename(
        key, source_path, source_info.sha256, directory
    )
    return _change_read_binding(
        project_root,
        key,
        None,
        new_filename,
        None,
        source_info,
        preview_registry=original,
        task_id=task_id,
        repository_root=repository_root,
        copy_source=source_path,
        added_tables=(),
        add=True,
    )


def set_read(
    project_root: Path,
    key: str,
    database_filename: str,
    *,
    task_id: str | None = None,
    repository_root: Path | None = None,
) -> OperationResult:
    """Switch an existing read binding to another validated database file."""
    _validate_optional_task_id(task_id)
    _validate_database_filename(database_filename)
    original = _read_registry(registry_path(project_root))
    read_databases = _read_database_mapping(original)
    old_filename = _read_database_filename(read_databases, key)
    if database_filename == old_filename:
        raise RegistryError(f"{key} is already bound to {database_filename}")
    old_info = _inspect_database(_database_file_path(project_root, old_filename))
    new_info = _inspect_database(_database_file_path(project_root, database_filename))
    added_tables = _require_same_tables(old_info, new_info)
    return _change_read_binding(
        project_root,
        key,
        old_filename,
        database_filename,
        old_info,
        new_info,
        preview_registry=original,
        task_id=task_id,
        repository_root=repository_root,
        copy_source=None,
        added_tables=added_tables,
    )


def _change_read_binding(
    project_root: Path,
    key: str,
    old_filename: str | None,
    new_filename: str,
    old_info: _DatabaseInspection | None,
    new_info: _DatabaseInspection,
    *,
    preview_registry: bytes,
    task_id: str | None,
    repository_root: Path | None,
    copy_source: Path | None,
    added_tables: tuple[str, ...],
    add: bool = False,
) -> OperationResult:
    operation = "add-read" if add else "install-read" if copy_source is not None else "set-read"
    print(f"read_databases KEY: {key}")
    if copy_source is not None:
        print(f"source path: {copy_source}")
    if old_info is not None:
        print(f"old filename: {old_filename}")
        print(f"old size_bytes: {old_info.size_bytes}")
        print(f"old sha256: {old_info.sha256}")
    print(f"target filename: {new_filename}" if add else f"new filename: {new_filename}")
    print(f"new size_bytes: {new_info.size_bytes}")
    print(f"new sha256: {new_info.sha256}")
    if add:
        print(f"tables: {','.join(sorted(new_info.tables)) or 'none'}")
    print(f"added_tables={','.join(added_tables) or 'none'}")
    if not _stdin_is_interactive():
        raise RegistryError(
            "interactive terminal required: stdin is not a TTY; no changes were made",
            status="INTERACTIVE_TERMINAL_REQUIRED",
        )
    try:
        answer = _read_terminal_confirmation("Type y to confirm: ")
    except (EOFError, OSError) as exc:
        raise RegistryError(
            "terminal confirmation could not be read; no changes were made"
        ) from exc
    if answer != "y":
        raise RegistryError("confirmation was not exactly 'y'; no changes were made")

    directory = database_directory(project_root)
    registry = registry_path(project_root)
    changelog = changelog_path(project_root)
    target = directory / new_filename
    copied_identity: tuple[int, int] | None = None
    with _write_lease(project_root, task_id, None):
        current = _read_registry(registry)
        before_hash = hashlib.sha256(current).hexdigest()
        if current != preview_registry:
            raise RegistryError(
                "registry changed after the preview; no changes were made",
                status="REGISTRY_CHANGED_DURING_CONFIRMATION",
            )
        _require_verified(project_root)
        mapped = _read_database_mapping(current)
        if add:
            if key in mapped:
                raise RegistryError(
                    f"read_databases key already exists: {key}; use install-read to replace it",
                    status="READ_KEY_EXISTS",
                )
        else:
            if _read_database_filename(mapped, key) != old_filename:
                raise RegistryError(
                    "read binding changed after the preview; no changes were made",
                    status="REGISTRY_CHANGED_DURING_CONFIRMATION",
                )
            assert old_info is not None
            _require_database_signature(old_info)
        _require_database_signature(new_info)
        payload = _updated_read_database(current, key, new_filename, add=add)
        after_hash = hashlib.sha256(payload).hexdigest()
        confirmed_at = _utc_now()
        row = _change_row(
            operation=operation,
            task_id=task_id,
            before_hash=before_hash,
            after_hash=after_hash,
            authorization_path=None,
            repository_root=repository_root or project_root,
            evidence=[],
            note=(
                f"Added read_databases[{key}] as {new_filename} after terminal confirmation."
                if add
                else f"Changed read_databases[{key}] from {old_filename} to {new_filename} "
                "after terminal confirmation."
            ),
            time_utc=confirmed_at,
            confirmation={"time_utc": confirmed_at, "method": "interactive_terminal_y"},
        )
        row.update(
            {
                "key": key,
                "old_database_filename": old_filename,
                "new_database_filename": new_filename,
                "old_database_sha256": old_info.sha256 if old_info is not None else None,
                "new_database_sha256": new_info.sha256,
                "added_tables": list(added_tables),
            }
        )
        original_changelog = changelog.read_bytes()
        if original_changelog and not original_changelog.endswith(b"\n"):
            raise RegistryError(
                "changelog must end with a newline before a read binding change"
            )
        changelog_row = _serialize_changelog_row(row)
        try:
            if copy_source is not None:
                _require_install_space(directory, new_info.size_bytes)
                copied_identity = _copy_database_exclusive(
                    copy_source, target, new_info.signature
                )
            if copied_identity is not None:
                copied_sha256 = _database_sha256(target)
                if copied_sha256 != new_info.sha256:
                    raise RegistryError(
                        "copied database SHA-256 does not match the source",
                        status="COPY_HASH_MISMATCH",
                    )
            _atomic_replace_registry(registry, payload, before_hash)
            _append_changelog(changelog, (row,))
            verification = verify_registry(project_root)
            if verification.status != "OK":
                raise RegistryError(
                    "post-write registry verification failed: "
                    f"{verification.status} {verification.detail or ''}".strip(),
                    status="VERIFY_AFTER_WRITE_FAILED",
                )
        except Exception as exc:
            rollback_error: Exception | None = None
            try:
                _rollback_read_binding(
                    registry,
                    changelog,
                    current,
                    original_changelog,
                    payload,
                    changelog_row,
                )
            except Exception as rollback_exc:
                rollback_error = rollback_exc
            if copied_identity is not None:
                try:
                    _remove_created_database(target, copied_identity)
                    copied_identity = None
                except Exception as cleanup_exc:
                    rollback_error = rollback_error or cleanup_exc
            if rollback_error is not None:
                raise RegistryError(
                    "read binding write failed and rollback was incomplete: "
                    f"{rollback_error}",
                    status="ROLLBACK_INCOMPLETE",
                ) from exc
            if isinstance(exc, RegistryError):
                if exc.status == "COPY_HASH_MISMATCH":
                    raise RegistryError(
                        "copied database SHA-256 does not match the source; copy removed",
                        status="COPY_HASH_MISMATCH",
                    ) from exc
                raise
            raise RegistryError(f"read binding write failed: {exc}") from exc

        return OperationResult(
            operation, before_hash, after_hash, task_id, added_tables=added_tables
        )


def _change_writable(
    project_root: Path,
    database_filename: str,
    *,
    operation: str,
    task_id: str | None,
    repository_root: Path | None,
) -> OperationResult:
    """Preview, confirm, and audit one writable registry change."""
    if task_id is not None and (not task_id.strip() or task_id.strip() != task_id):
        raise RegistryError("task-id note must be nonempty and trimmed when supplied")
    _validate_database_filename(database_filename)
    registry = registry_path(project_root)
    original = _read_registry(registry)
    before_hash = hashlib.sha256(original).hexdigest()
    add = operation == "add"
    preview = _updated_registry(original, database_filename, add=add)
    before_values = _writable_database_names(original)
    after_values = _writable_database_names(preview)

    print(f"Registry file: {registry}")
    print(f"Database to {operation}: {database_filename}")
    print(f"writable_databases before: {json.dumps(before_values, ensure_ascii=False)}")
    print(f"writable_databases after: {json.dumps(after_values, ensure_ascii=False)}")
    if not _stdin_is_interactive():
        raise RegistryError(
            "interactive terminal required: stdin is not a TTY; no changes were made",
            status="INTERACTIVE_TERMINAL_REQUIRED",
        )
    try:
        answer = _read_terminal_confirmation("Type y to confirm: ")
    except (EOFError, OSError) as exc:
        raise RegistryError(
            "terminal confirmation could not be read; no changes were made"
        ) from exc
    if answer != "y":
        raise RegistryError("confirmation was not exactly 'y'; no changes were made")

    confirmed_at = _utc_now()
    with _write_lease(project_root, task_id, None):
        current = _read_registry(registry)
        current_hash = hashlib.sha256(current).hexdigest()
        if current_hash != before_hash:
            raise RegistryError(
                "registry changed after the preview; no changes were made",
                status="REGISTRY_CHANGED_DURING_CONFIRMATION",
            )
        _require_verified(project_root)
        payload = _updated_registry(current, database_filename, add=add)
        _atomic_replace_registry(registry, payload, before_hash)
        after_hash = hashlib.sha256(payload).hexdigest()
        verb = "Added" if add else "Removed"
        row = _change_row(
            operation=operation,
            task_id=task_id,
            before_hash=before_hash,
            after_hash=after_hash,
            authorization_path=None,
            repository_root=repository_root or project_root,
            evidence=[],
            note=f"{verb} {database_filename} after terminal confirmation.",
            time_utc=confirmed_at,
            confirmation={"time_utc": confirmed_at, "method": "interactive_terminal_y"},
        )
        _append_changelog(changelog_path(project_root), (row,))
        return OperationResult(operation, before_hash, after_hash, task_id)


def _validate_optional_task_id(task_id: str | None) -> None:
    if task_id is not None and (not task_id.strip() or task_id.strip() != task_id):
        raise RegistryError("task-id note must be nonempty and trimmed when supplied")


def _read_database_mapping(raw: bytes) -> dict[str, str]:
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RegistryError("registry is not valid UTF-8 JSON") from exc
    if not isinstance(parsed, dict):
        raise RegistryError("registry must be a JSON object")
    document = cast(dict[str, object], parsed)
    value = document.get("read_databases")
    if not isinstance(value, dict):
        raise RegistryError("read_databases must be an object of keys and filenames")
    mapping: dict[str, str] = {}
    for raw_key, raw_filename in cast(dict[object, object], value).items():
        if not isinstance(raw_key, str) or not isinstance(raw_filename, str):
            raise RegistryError("read_databases must map string keys to filenames")
        _validate_database_filename(raw_filename)
        mapping[raw_key] = raw_filename
    return mapping


def _read_database_filename(mapping: dict[str, str], key: str) -> str:
    if key not in mapping:
        raise RegistryError(f"unknown read_databases key: {key}", status="UNKNOWN_READ_KEY")
    return mapping[key]


def _updated_read_database(
    original: bytes, key: str, database_filename: str, *, add: bool = False
) -> bytes:
    _validate_database_filename(database_filename)
    try:
        text = original.decode("utf-8")
        parsed: object = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RegistryError("registry is not valid UTF-8 JSON") from exc
    if not isinstance(parsed, dict):
        raise RegistryError("registry must be a JSON object")
    document = cast(dict[str, object], parsed)
    raw_mapping = document.get("read_databases")
    if not isinstance(raw_mapping, dict):
        raise RegistryError("read_databases must be an object of keys and filenames")
    mapping = cast(dict[object, object], raw_mapping)
    if add and key in mapping:
        raise RegistryError(
            f"read_databases key already exists: {key}; use install-read to replace it",
            status="READ_KEY_EXISTS",
        )
    if not add and key not in mapping:
        raise RegistryError(f"unknown read_databases key: {key}", status="UNKNOWN_READ_KEY")
    mapping[key] = database_filename
    indent = _detect_indent(text)
    ensure_ascii = "\\u" in text
    rendered = json.dumps(document, ensure_ascii=ensure_ascii, indent=indent)
    if text.endswith("\r\n"):
        rendered += "\r\n"
    elif text.endswith("\n"):
        rendered += "\n"
    return rendered.encode("utf-8")


def _validate_read_database_key(key: str) -> None:
    if not _READ_DATABASE_KEY_PATTERN.fullmatch(key):
        raise RegistryError(
            "read database key must start with LOTTOLAB_, end with _DB, and contain only "
            "uppercase letters, digits, and underscores",
            status="INVALID_READ_KEY",
        )


def _database_file_path(project_root: Path, database_filename: str) -> Path:
    _validate_database_filename(database_filename)
    data_directory = project_root / "data"
    directory = database_directory(project_root)
    for path, label in (
        (project_root, "project root"),
        (data_directory, "data directory"),
        (directory, "database directory"),
    ):
        _reject_symlink(path, label)
    path = directory / database_filename
    _reject_symlink(path, "database file")
    return path


def _prepare_install_source(project_root: Path, source_file: Path) -> Path:
    _reject_symlink(source_file, "source database")
    try:
        source_stat = source_file.lstat()
        if not stat.S_ISREG(source_stat.st_mode):
            raise RegistryError("source database must be a regular file")
        source = source_file.resolve(strict=True)
        resolved_stat = source.lstat()
        source_stat_after = source_file.lstat()
        database_directory_path = database_directory(project_root).resolve(strict=True)
    except RegistryError:
        raise
    except OSError as exc:
        raise RegistryError(f"cannot inspect source database {source_file}: {exc}") from exc
    if (
        not stat.S_ISREG(source_stat_after.st_mode)
        or _database_signature(source_stat) != _database_signature(source_stat_after)
        or _database_signature(source_stat_after) != _database_signature(resolved_stat)
    ):
        raise RegistryError(
            "source database changed during path validation", status="DATABASE_CHANGED"
        )
    if source == database_directory_path or source.is_relative_to(database_directory_path):
        raise RegistryError(
            "source database must be outside data/databases",
            status="SOURCE_INSIDE_DATABASE_DIRECTORY",
        )
    return source


def _inspect_database(path: Path) -> _DatabaseInspection:
    _reject_symlink(path, "database file")
    try:
        before = path.lstat()
    except OSError as exc:
        raise RegistryError(f"cannot inspect database file {path}: {exc}") from exc
    if not stat.S_ISREG(before.st_mode):
        raise RegistryError(f"database must be a regular file: {path}")
    signature = _database_signature(before)
    sha256 = _database_sha256(path)
    try:
        uri = f"{path.resolve(strict=True).as_uri()}?mode=ro&immutable=1"
        connection = sqlite3.connect(uri, uri=True)
    except (OSError, sqlite3.Error) as exc:
        raise RegistryError(
            f"database quick_check failed for {path}: {exc}",
            status="DATABASE_QUICK_CHECK_FAILED",
        ) from exc
    try:
        quick_check = connection.execute("PRAGMA quick_check").fetchall()
        if quick_check != [("ok",)]:
            raise RegistryError(
                f"database quick_check failed for {path}: {quick_check!r}",
                status="DATABASE_QUICK_CHECK_FAILED",
            )
        rows = connection.execute(
            "SELECT name FROM sqlite_master "
            "WHERE type = 'table' AND name NOT LIKE 'sqlite_%' ORDER BY name"
        ).fetchall()
        tables = frozenset(row[0] for row in rows if isinstance(row[0], str))
    except sqlite3.Error as exc:
        raise RegistryError(
            f"database quick_check failed for {path}: {exc}",
            status="DATABASE_QUICK_CHECK_FAILED",
        ) from exc
    finally:
        connection.close()
    try:
        after = path.lstat()
    except OSError as exc:
        raise RegistryError(f"database changed during inspection: {path}: {exc}") from exc
    if _database_signature(after) != signature:
        raise RegistryError(
            f"database changed during inspection: {path}", status="DATABASE_CHANGED"
        )
    return _DatabaseInspection(path, before.st_size, sha256, tables, signature)


def _database_signature(metadata: os.stat_result) -> tuple[int, int, int, int]:
    return (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns)


def _require_database_signature(info: _DatabaseInspection) -> None:
    try:
        metadata = info.path.lstat()
    except OSError as exc:
        raise RegistryError(f"database changed after preview: {info.path}: {exc}") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise RegistryError(f"database changed after preview: {info.path}")
    if _database_signature(metadata) != info.signature:
        raise RegistryError(
            f"database changed after preview: {info.path}", status="DATABASE_CHANGED"
        )


def _database_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    try:
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1024 * 1024), b""):
                digest.update(chunk)
    except OSError as exc:
        raise RegistryError(f"cannot hash database file {path}: {exc}") from exc
    return digest.hexdigest()


def _require_same_tables(
    old_info: _DatabaseInspection, new_info: _DatabaseInspection
) -> tuple[str, ...]:
    missing_tables = sorted(old_info.tables - new_info.tables)
    if missing_tables:
        raise RegistryError(
            "database table set does not match: missing tables from the currently "
            "bound database: "
            + ", ".join(missing_tables),
            status="DATABASE_TABLES_MISMATCH",
        )
    return tuple(sorted(new_info.tables - old_info.tables))


def _require_install_space(directory: Path, source_size_bytes: int) -> None:
    try:
        available = _available_disk_bytes(directory)
    except OSError as exc:
        raise RegistryError(f"cannot determine free space for {directory}: {exc}") from exc
    required = source_size_bytes + 2 * 1024 * 1024 * 1024
    if available < required:
        raise RegistryError(
            f"insufficient free space: {available} bytes available, {required} bytes required",
            status="INSUFFICIENT_DISK_SPACE",
        )


def _available_disk_bytes(directory: Path) -> int:
    return shutil.disk_usage(directory).free


def _new_read_database_filename(
    key: str, source_path: Path, source_sha256: str, directory: Path
) -> str:
    key_slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", key).strip(".-_") or "read-db"
    source_slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", source_path.stem).strip(".-_") or "database"
    base = f"{source_slug[:72]}-{key_slug[:48]}-{source_sha256[:12]}.sqlite3"
    candidate = base
    index = 2
    while os.path.lexists(directory / candidate):
        candidate = f"{base[:-8]}-{index}.sqlite3"
        index += 1
    _validate_database_filename(candidate)
    return candidate


def _copy_database_exclusive(
    source: Path,
    target: Path,
    expected_signature: tuple[int, int, int, int],
) -> tuple[int, int]:
    source_fd = -1
    target_fd = -1
    target_identity: tuple[int, int] | None = None
    try:
        source_fd = os.open(source, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
        if _database_signature(os.fstat(source_fd)) != expected_signature:
            raise RegistryError("source database changed after preview", status="DATABASE_CHANGED")
        target_fd = os.open(
            target,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0),
            0o600,
        )
        target_stat = os.fstat(target_fd)
        target_identity = (target_stat.st_dev, target_stat.st_ino)
        with (
            os.fdopen(source_fd, "rb") as source_handle,
            os.fdopen(target_fd, "wb") as target_handle,
        ):
            source_fd = -1
            target_fd = -1
            shutil.copyfileobj(source_handle, target_handle, length=1024 * 1024)
            target_handle.flush()
            os.fsync(target_handle.fileno())
        if _database_signature(os.stat(source, follow_symlinks=False)) != expected_signature:
            raise RegistryError("source database changed while copying", status="DATABASE_CHANGED")
        _fsync_directory(target.parent)
        assert target_identity is not None
        return target_identity
    except Exception as exc:
        if source_fd >= 0:
            os.close(source_fd)
        if target_fd >= 0:
            os.close(target_fd)
        if target_identity is not None:
            try:
                _remove_created_database(target, target_identity)
            except Exception as cleanup_exc:
                raise RegistryError(
                    f"database copy failed and partial copy cleanup failed: {cleanup_exc}",
                    status="ROLLBACK_INCOMPLETE",
                ) from exc
        if isinstance(exc, RegistryError):
            raise
        raise RegistryError(f"database copy failed: {exc}") from exc


def _remove_created_database(path: Path, identity: tuple[int, int]) -> None:
    try:
        metadata = path.lstat()
    except FileNotFoundError:
        return
    except OSError as exc:
        raise RegistryError(f"cannot inspect copied database for cleanup: {exc}") from exc
    if stat.S_ISLNK(metadata.st_mode) or not stat.S_ISREG(metadata.st_mode):
        raise RegistryError("copied database changed before cleanup; refusing to remove it")
    if (metadata.st_dev, metadata.st_ino) != identity:
        raise RegistryError(
            "copied database identity changed before cleanup; refusing to remove it"
        )
    try:
        path.unlink()
        _fsync_directory(path.parent)
    except OSError as exc:
        raise RegistryError(f"cannot remove failed database copy: {exc}") from exc


def _rollback_read_binding(
    registry: Path,
    changelog: Path,
    original_registry: bytes,
    original_changelog: bytes,
    updated_registry: bytes,
    appended_row: bytes,
) -> None:
    current_log = changelog.read_bytes()
    if current_log != original_changelog:
        suffix = current_log[len(original_changelog) :]
        if not current_log.startswith(original_changelog) or not appended_row.startswith(suffix):
            raise RegistryError("changelog changed unexpectedly; rollback cannot safely continue")
        _atomic_replace_file_bytes(
            changelog,
            original_changelog,
            hashlib.sha256(current_log).hexdigest(),
            label="changelog",
        )
    current_registry = _read_registry(registry)
    if current_registry != original_registry:
        if current_registry != updated_registry:
            raise RegistryError("registry changed unexpectedly; rollback cannot safely continue")
        _atomic_replace_registry(
            registry,
            original_registry,
            hashlib.sha256(updated_registry).hexdigest(),
        )


def _serialize_changelog_row(row: dict[str, object]) -> bytes:
    return (
        json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("utf-8")


def _writable_database_names(raw: bytes) -> list[str]:
    try:
        parsed: object = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RegistryError("registry is not valid UTF-8 JSON") from exc
    if not isinstance(parsed, dict):
        raise RegistryError("registry must be a JSON object")
    document = cast(dict[str, object], parsed)
    writable = document.get("writable_databases")
    if not isinstance(writable, list):
        raise RegistryError("writable_databases must be a list of filenames")
    values = cast(list[object], writable)
    if any(not isinstance(value, str) for value in values):
        raise RegistryError("writable_databases must be a list of filenames")
    return cast(list[str], values)


def _stdin_is_interactive() -> bool:
    return sys.stdin.isatty()


def _read_terminal_confirmation(prompt: str) -> str:
    return input(prompt)


def backfill_changelog(
    project_root: Path,
    entries_file: Path,
    *,
    task_id: str,
    authorization_file: Path,
    repository_root: Path | None = None,
) -> OperationResult:
    """Append validated historical entries without modifying the registry."""
    authorization_path = _check_authorization(task_id, authorization_file)
    with _write_lease(project_root, task_id, authorization_path):
        registry = registry_path(project_root)
        registry_bytes = _read_registry(registry)
        current_hash = hashlib.sha256(registry_bytes).hexdigest()
        try:
            parsed_entries: object = json.loads(entries_file.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, json.JSONDecodeError) as exc:
            raise RegistryError(f"cannot read entries JSON {entries_file}: {exc}") from exc
        entries = _validate_backfill_entries(parsed_entries, current_hash)

        verification = verify_registry(project_root)
        if verification.status == "BROKEN_CHAIN":
            raise RegistryError(
                f"cannot backfill a broken changelog: {verification.detail}",
                status="BROKEN_CHAIN",
                exit_code=VERIFY_EXIT_CODES["BROKEN_CHAIN"],
            )
        previous_after = verification.changelog_after_sha256
        if previous_after is not None and entries[0]["before_sha256"] != previous_after:
            raise RegistryError(
                "backfill chain does not continue from the existing changelog",
                status="BACKFILL_CHAIN_MISMATCH",
            )

        rows: list[dict[str, object]] = []
        git_root = repository_root or project_root
        for entry in entries:
            original_task_id = cast(str, entry["task_id"])
            entry_note = entry.get("note")
            note = entry_note if isinstance(entry_note, str) else ""
            note = f"{note} Backfilled by {task_id}." if note else f"Backfilled by {task_id}."
            row = _change_row(
                operation="backfill",
                task_id=original_task_id,
                before_hash=cast(str, entry["before_sha256"]),
                after_hash=cast(str, entry["after_sha256"]),
                authorization_path=authorization_path,
                repository_root=git_root,
                evidence=cast(list[str], entry["evidence"]),
                note=note,
                time_utc=cast(str, entry["time"]),
                status=cast(str, entry["status"]),
            )
            row["authorized_by_task_id"] = task_id
            rows.append(row)

        if _file_sha256(registry) != current_hash:
            raise RegistryError(
                "REGISTRY_CHANGED_DURING_EDIT",
                status="REGISTRY_CHANGED_DURING_EDIT",
            )
        _append_changelog(changelog_path(project_root), tuple(rows))
        return OperationResult(
            "backfill",
            cast(str, entries[0]["before_sha256"]),
            cast(str, entries[-1]["after_sha256"]),
            task_id,
            len(entries),
        )


def _parse_changelog(raw: bytes) -> _ParsedChangelog:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return _ParsedChangelog((), "BROKEN_CHAIN", "changelog is not UTF-8")
    rows: list[dict[str, object]] = []
    previous_after: str | None = None
    for line_number, line in enumerate(text.splitlines(), start=1):
        try:
            value: object = json.loads(line)
        except json.JSONDecodeError:
            return _ParsedChangelog(
                tuple(rows), "BROKEN_CHAIN", f"line {line_number} is not valid JSON"
            )
        if not isinstance(value, dict):
            return _ParsedChangelog(
                tuple(rows), "BROKEN_CHAIN", f"line {line_number} is not an object"
            )
        row = cast(dict[str, object], value)
        before_hash = _string_field(row, "before_sha256")
        after_hash = _string_field(row, "after_sha256")
        if (
            before_hash is None
            or after_hash is None
            or not _SHA256_PATTERN.fullmatch(before_hash)
            or not _SHA256_PATTERN.fullmatch(after_hash)
        ):
            return _ParsedChangelog(
                tuple(rows), "BROKEN_CHAIN", f"line {line_number} has invalid SHA-256 fields"
            )
        if "confirmation" in row and not _valid_terminal_confirmation(row):
            return _ParsedChangelog(
                tuple(rows), "BROKEN_CHAIN", f"line {line_number} has invalid confirmation metadata"
            )
        if _string_field(row, "task_id") is None and not _valid_terminal_confirmation(row):
            return _ParsedChangelog(
                tuple(rows),
                "BROKEN_CHAIN",
                f"line {line_number} has neither task_id nor terminal confirmation metadata",
            )
        if previous_after is not None and before_hash != previous_after:
            return _ParsedChangelog(
                tuple(rows), "BROKEN_CHAIN", f"line {line_number} does not continue the prior hash"
            )
        rows.append(row)
        previous_after = after_hash
    if not rows:
        return _ParsedChangelog((), "BROKEN_CHAIN", "changelog contains no JSON records")
    return _ParsedChangelog(tuple(rows), "OK")


def _valid_terminal_confirmation(row: dict[str, object]) -> bool:
    confirmation = row.get("confirmation")
    if not isinstance(confirmation, dict):
        return False
    metadata = cast(dict[str, object], confirmation)
    method = metadata.get("method")
    time_value = metadata.get("time_utc")
    if method != "interactive_terminal_y" or not isinstance(time_value, str):
        return False
    try:
        datetime.fromisoformat(time_value.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def _validate_backfill_entries(value: object, current_hash: str) -> list[dict[str, object]]:
    if not isinstance(value, list) or not value:
        raise RegistryError("entries must be a nonempty JSON array")
    entries: list[dict[str, object]] = []
    previous_after: str | None = None
    for index, item in enumerate(cast(list[object], value)):
        if not isinstance(item, dict):
            raise RegistryError(f"entry {index + 1} must be a JSON object")
        entry = cast(dict[str, object], item)
        required = ("time", "task_id", "before_sha256", "after_sha256", "evidence", "status")
        if any(field not in entry for field in required):
            raise RegistryError(f"entry {index + 1} is missing a required field")
        for field in required:
            if field == "evidence":
                continue
            field_value = entry[field]
            if not isinstance(field_value, str) or not field_value:
                raise RegistryError(f"entry {index + 1} has an invalid text field")
        before_hash = cast(str, entry["before_sha256"])
        after_hash = cast(str, entry["after_sha256"])
        if not _SHA256_PATTERN.fullmatch(before_hash) or not _SHA256_PATTERN.fullmatch(after_hash):
            raise RegistryError(f"entry {index + 1} has an invalid SHA-256")
        evidence = entry["evidence"]
        if not isinstance(evidence, list):
            raise RegistryError(f"entry {index + 1} evidence must be a list of paths")
        evidence_paths: list[str] = []
        for evidence_path in cast(list[object], evidence):
            if not isinstance(evidence_path, str):
                raise RegistryError(f"entry {index + 1} evidence must be a list of paths")
            evidence_paths.append(evidence_path)
        if previous_after is not None and before_hash != previous_after:
            raise RegistryError(f"entry {index + 1} does not continue the prior backfill hash")
        entry["evidence"] = evidence_paths
        entries.append(entry)
        previous_after = after_hash
    if cast(str, entries[-1]["after_sha256"]) != current_hash:
        raise RegistryError("the last backfill after_sha256 does not match the current registry")
    return entries


def _require_verified(project_root: Path) -> None:
    result = verify_registry(project_root)
    if result.status != "OK":
        raise RegistryError(
            f"registry verification is {result.status}; run backfill before add/remove",
            status="VERIFY_NOT_OK",
        )


def _updated_registry(original: bytes, database_filename: str, *, add: bool) -> bytes:
    try:
        text = original.decode("utf-8")
        parsed: object = json.loads(text)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise RegistryError("registry is not valid UTF-8 JSON") from exc
    if not isinstance(parsed, dict):
        raise RegistryError("registry must be a JSON object")
    document = cast(dict[str, object], parsed)
    writable = document.get("writable_databases")
    if not isinstance(writable, list):
        raise RegistryError("writable_databases must be a list of filenames")
    values: list[str] = []
    for item in cast(list[object], writable):
        if not isinstance(item, str):
            raise RegistryError("writable_databases must be a list of filenames")
        values.append(item)
    document["writable_databases"] = values
    if add:
        if database_filename in values:
            raise RegistryError(f"{database_filename} is already writable")
        values.append(database_filename)
    else:
        if database_filename not in values:
            raise RegistryError(f"{database_filename} is not writable")
        values.remove(database_filename)

    indent = _detect_indent(text)
    ensure_ascii = "\\u" in text
    rendered = json.dumps(document, ensure_ascii=ensure_ascii, indent=indent)
    if text.endswith("\r\n"):
        rendered += "\r\n"
    elif text.endswith("\n"):
        rendered += "\n"
    return rendered.encode("utf-8")


def _detect_indent(text: str) -> int | str | None:
    indents = re.findall(r"(?m)^([ \t]+)\S", text)
    if not indents:
        return None
    return min(indents, key=len)


def _validate_database_filename(filename: str) -> None:
    if (
        not filename
        or filename in {".", ".."}
        or Path(filename).name != filename
        or "/" in filename
        or "\\" in filename
    ):
        raise RegistryError("DB filename must be a basename without path separators")


def _check_authorization(task_id: str, authorization_file: Path) -> Path:
    if not task_id or task_id.strip() != task_id:
        raise RegistryError(
            "task-id must be a nonempty, trimmed value", status="AUTHORIZATION_REQUIRED"
        )
    if not authorization_file.is_absolute():
        raise RegistryError(
            "authorization-file must be an absolute path",
            status="AUTHORIZATION_REQUIRED",
        )
    if not authorization_file.is_file():
        raise RegistryError(
            f"authorization-file does not exist: {authorization_file}",
            status="AUTHORIZATION_REQUIRED",
        )
    try:
        contents = authorization_file.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        raise RegistryError(
            f"cannot read authorization-file: {exc}",
            status="AUTHORIZATION_REQUIRED",
        ) from exc
    required_phrase = f"我授權 {task_id}"
    if required_phrase not in contents:
        raise RegistryError(
            f"authorization-file must contain {required_phrase}",
            status="AUTHORIZATION_REQUIRED",
        )
    return authorization_file


@contextmanager
def _write_lease(
    project_root: Path,
    task_id: str | None,
    authorization_path: Path | None,
) -> Generator[None]:
    data_directory = project_root / "data"
    directory = database_directory(project_root)
    _reject_symlink(project_root, "project root")
    for path, label in ((data_directory, "data directory"), (directory, "database directory")):
        _reject_symlink(path, label)
        try:
            path.mkdir(exist_ok=True)
        except OSError as exc:
            raise RegistryError(f"cannot create {label} {path}: {exc}") from exc

    locks = directory / "locks"
    _reject_symlink(locks, "locks directory")
    try:
        locks.mkdir(exist_ok=True)
    except OSError as exc:
        raise RegistryError(f"cannot create locks directory {locks}: {exc}") from exc

    lease = locks / LEASE_FILENAME
    _reject_symlink(lease, "lease")
    lease_bytes = (
        json.dumps(
            {
                "task_id": task_id,
                "mode": "WRITE",
                "started_at": _utc_now(),
                "expected_end_at": (datetime.now(UTC) + timedelta(minutes=30))
                .isoformat()
                .replace("+00:00", "Z"),
                "authorization_path": (
                    str(authorization_path) if authorization_path is not None else None
                ),
            },
            ensure_ascii=False,
            sort_keys=True,
            indent=2,
        )
        + "\n"
    )
    identity: tuple[int, int] | None = None
    try:
        with lease.open("x", encoding="utf-8") as handle:
            identity_stat = os.fstat(handle.fileno())
            identity = (identity_stat.st_dev, identity_stat.st_ino)
            handle.write(lease_bytes)
            handle.flush()
            os.fsync(handle.fileno())
    except FileExistsError as exc:
        if lease.is_symlink():
            content = "<lease path is a symlink; target was not read>"
        else:
            try:
                content = lease.read_text(encoding="utf-8")
            except (OSError, UnicodeError) as read_error:
                content = f"<cannot read existing lease: {read_error}>"
        raise RegistryError(
            f"WAITING_ON_LEASE\n{content}",
            status="WAITING_ON_LEASE",
            exit_code=VERIFY_EXIT_CODES["WAITING_ON_LEASE"],
        ) from exc
    except OSError as exc:
        if identity is not None:
            _release_lease(lease, locks, identity)
        raise RegistryError(f"cannot create lease {lease}: {exc}") from exc

    assert identity is not None
    try:
        yield
    finally:
        _release_lease(lease, locks, identity)


def _release_lease(lease: Path, locks: Path, identity: tuple[int, int]) -> None:
    try:
        metadata = lease.lstat()
        if stat.S_ISLNK(metadata.st_mode) or (metadata.st_dev, metadata.st_ino) != identity:
            return
        lease.unlink()
        _fsync_directory(locks)
    except FileNotFoundError:
        return
    except OSError:
        return


def _read_registry(path: Path) -> bytes:
    _reject_symlink(path.parent, "database directory")
    _reject_symlink(path, "registry")
    try:
        return path.read_bytes()
    except OSError as exc:
        raise RegistryError(f"cannot read registry {path}: {exc}") from exc


def _atomic_replace_registry(path: Path, payload: bytes, expected_hash: str) -> None:
    _reject_symlink(path.parent, "database directory")
    _reject_symlink(path, "registry")
    try:
        file_mode = stat.S_IMODE(path.stat().st_mode)
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{REGISTRY_FILENAME}.", suffix=".tmp", dir=path.parent
        )
    except OSError as exc:
        raise RegistryError(f"cannot prepare atomic registry write: {exc}") from exc
    temporary = Path(temp_name)
    replaced = False
    try:
        os.fchmod(descriptor, file_mode)
        _write_all(descriptor, payload)
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1

        if _file_sha256(path) != expected_hash:
            raise RegistryError(
                "REGISTRY_CHANGED_DURING_EDIT",
                status="REGISTRY_CHANGED_DURING_EDIT",
            )
        os.replace(temporary, path)
        replaced = True
        _fsync_directory(path.parent)
    except RegistryError:
        raise
    except OSError as exc:
        raise RegistryError(f"atomic registry write failed: {exc}") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if not replaced:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass


def _atomic_replace_file_bytes(
    path: Path, payload: bytes, expected_hash: str, *, label: str
) -> None:
    _reject_symlink(path.parent, f"{label} directory")
    _reject_symlink(path, label)
    try:
        metadata = path.stat()
        if not stat.S_ISREG(metadata.st_mode):
            raise RegistryError(f"{label} must be a regular file")
        file_mode = stat.S_IMODE(metadata.st_mode)
        descriptor, temp_name = tempfile.mkstemp(
            prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
        )
    except RegistryError:
        raise
    except OSError as exc:
        raise RegistryError(f"cannot prepare atomic {label} restore: {exc}") from exc
    temporary = Path(temp_name)
    replaced = False
    try:
        os.fchmod(descriptor, file_mode)
        _write_all(descriptor, payload)
        os.fsync(descriptor)
        os.close(descriptor)
        descriptor = -1
        if _file_sha256(path) != expected_hash:
            raise RegistryError(f"{label} changed before atomic restore")
        os.replace(temporary, path)
        replaced = True
        _fsync_directory(path.parent)
    except RegistryError:
        raise
    except OSError as exc:
        raise RegistryError(f"atomic {label} restore failed: {exc}") from exc
    finally:
        if descriptor >= 0:
            os.close(descriptor)
        if not replaced:
            try:
                temporary.unlink()
            except FileNotFoundError:
                pass
            except OSError:
                pass


def _append_changelog(path: Path, rows: tuple[dict[str, object], ...]) -> None:
    _reject_symlink(path.parent, "database directory")
    _reject_symlink(path, "changelog")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0)
        descriptor = os.open(path, flags, 0o600)
    except OSError as exc:
        raise RegistryError(f"cannot open changelog for append: {exc}") from exc
    try:
        if not stat.S_ISREG(os.fstat(descriptor).st_mode):
            raise RegistryError("changelog must be a regular file")
        payload = "".join(
            json.dumps(row, ensure_ascii=False, sort_keys=True, separators=(",", ":")) + "\n"
            for row in rows
        ).encode("utf-8")
        _write_all(descriptor, payload)
        os.fsync(descriptor)
    except RegistryError:
        raise
    except OSError as exc:
        raise RegistryError(f"changelog append failed: {exc}") from exc
    finally:
        os.close(descriptor)
    _fsync_directory(path.parent)


def _write_all(descriptor: int, payload: bytes) -> None:
    view = memoryview(payload)
    while view:
        written = os.write(descriptor, view)
        if written <= 0:
            raise OSError("write returned no progress")
        view = view[written:]


def _fsync_directory(directory: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    descriptor = os.open(directory, flags)
    try:
        os.fsync(descriptor)
    finally:
        os.close(descriptor)


def _file_sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _change_row(
    *,
    operation: str,
    task_id: str | None,
    before_hash: str,
    after_hash: str,
    authorization_path: Path | None,
    repository_root: Path,
    evidence: list[str],
    note: str,
    time_utc: str | None = None,
    status: str = "RECORDED",
    confirmation: dict[str, str] | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "time_utc": time_utc or _utc_now(),
        "task_id": task_id,
        "file": REGISTRY_FILENAME,
        "operation": operation,
        "before_sha256": before_hash,
        "after_sha256": after_hash,
        "authorization_path": (
            str(authorization_path) if authorization_path is not None else None
        ),
        "tool": _tool_info(repository_root),
        "status": status,
        "evidence": evidence,
        "note": note,
    }
    if confirmation is not None:
        row["confirmation"] = confirmation
    return row


def _tool_info(repository_root: Path) -> dict[str, str] | None:
    try:
        completed = subprocess.run(
            ("git", "rev-parse", "HEAD"),
            cwd=repository_root,
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    commit = completed.stdout.strip()
    if not commit:
        return None
    return {"module": MODULE_NAME, "git_commit": commit}


def _utc_now() -> str:
    return datetime.now(UTC).isoformat().replace("+00:00", "Z")


def _string_field(row: dict[str, object], field: str) -> str | None:
    value = row.get(field)
    return value if isinstance(value, str) else None


def _reject_symlink(path: Path, label: str) -> None:
    try:
        if path.is_symlink():
            raise RegistryError(f"{label} must not be a symlink: {path}", status="SYMLINK_REJECTED")
    except OSError as exc:
        raise RegistryError(f"cannot inspect {label} {path}: {exc}") from exc
