#!/usr/bin/env python3
"""Merge one verified replay stage into the registered database, with terminal approval."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Generator
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

from fastapi.routing import APIRoute

if __package__:
    from .msa_main_freshness import check_main_freshness
else:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from tools.msa_main_freshness import check_main_freshness

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lottolab.infrastructure.persistence.database_registry import verify_registry
from lottolab.infrastructure.persistence.project_database_paths import (
    canonical_project_root,
    require_project_database_write_ready,
)
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    _EXECUTION_LINEAGE_OBJECT_NAMES,
    _LINEAGE_OBJECT_NAMES,
    EXECUTION_LINEAGE_SCHEMA_DDL,
    LINEAGE_SCHEMA_DDL,
    install_cell_lineage_schema,
    install_execution_lineage_schema,
    verify_cell_lineage_schema,
    verify_execution_lineage_schema,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    BASE_TABLES,
    TABLES_WITH_EXECUTION_LINEAGE,
    TABLES_WITH_LINEAGE,
    SQLiteBackfillStore,
    _acquire_writer_lock,
    validate_database_path,
)
from lottolab.infrastructure.persistence.replay_stage_manifest import (
    STAGE_MANIFEST_VERSION,
    validate_stage_merge_manifest,
)
from lottolab.interfaces.api.replay_backfill import create_replay_backfill_router
from lottolab.interfaces.cli.replay_backfill import (
    _CELL_KEY_COLUMNS,
    _MERGE_TABLES,
    _registered_backfill_database,
    _resolve_stage_source,
    _verify_stage_schema,
    import_stage_database,
    source_database_hash,
)


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _readonly(path: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _stage_info(source: Path, manifest_path: Path) -> tuple[dict[str, Any], str, str]:
    validate_database_path(source)
    if any(Path(str(source) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("stage has SQLite sidecars; checkpoint it before merging")
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("MERGE_PENDING.json is missing or a symlink")
    manifest_hash = _sha256(manifest_path)
    parsed: object = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(parsed, dict):
        raise ValueError("manifest must be an object")
    manifest = cast(dict[str, Any], parsed)
    if manifest.get("manifest_version") != STAGE_MANIFEST_VERSION:
        raise ValueError("a versioned per-run stage manifest is required")
    if manifest.get("db_path") != str(source):
        raise ValueError("manifest stage path does not match the source")
    stage_hash = source_database_hash(source)
    with closing(_readonly(source)) as connection:
        connection.execute("BEGIN")
        _verify_stage_schema(connection)
        validate_stage_merge_manifest(connection, manifest, db_sha256=stage_hash)
        for (payload,) in connection.execute("SELECT payload_json FROM replay_backfill_cells"):
            status = json.loads(payload).get("source_history_provenance_status")
            if not isinstance(status, str) or not status:
                raise ValueError("a stage cell is missing source history provenance")
    if _sha256(manifest_path) != manifest_hash or source_database_hash(source) != stage_hash:
        raise ValueError("stage or manifest changed during validation")
    return manifest, stage_hash, manifest_hash


def _verify_store_commit(commit: str) -> None:
    result = subprocess.run(
        ["git", "merge-base", "--is-ancestor", commit, "origin/main"],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ValueError("stage store commit is not an ancestor of origin/main")
    result = subprocess.run(
        [
            "git",
            "cat-file",
            "-e",
            f"{commit}:src/lottolab/infrastructure/persistence/replay_backfill_store.py",
        ],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        check=False,
    )
    if result.returncode:
        raise ValueError("stage store commit does not contain the replay store")


@contextmanager
def _lease(path: Path, task_id: str) -> Generator[None]:
    if path.parent.is_symlink():
        raise ValueError("lease directory is a symlink")
    path.parent.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    payload = {
        "task_id": task_id,
        "mode": "WRITE",
        "started_at": now.isoformat(),
        "expected_end_at": (now + timedelta(hours=1)).isoformat(),
        "authorization_path": "interactive terminal confirmation",
    }
    identity = None
    try:
        with path.open("x", encoding="utf-8") as stream:
            stat = os.fstat(stream.fileno())
            identity = (stat.st_dev, stat.st_ino)
            json.dump(payload, stream, ensure_ascii=False)
            stream.flush()
            os.fsync(stream.fileno())
    except FileExistsError as exc:
        content = "<symlink>" if path.is_symlink() else path.read_text(encoding="utf-8")
        raise RuntimeError(f"WAITING_ON_LEASE: {content}") from exc
    except BaseException:
        if identity is not None:
            try:
                metadata = path.lstat()
                if (metadata.st_dev, metadata.st_ino) == identity:
                    path.unlink()
            except FileNotFoundError:
                pass
        raise
    try:
        yield
    finally:
        try:
            stat = path.lstat()
            if not path.is_symlink() and (stat.st_dev, stat.st_ino) == identity:
                path.unlink()
        except FileNotFoundError:
            pass


def _check_target(target: Path, source: Path) -> None:
    # Byte-for-byte restore is only safe with a single, quiescent database file.
    if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("target has SQLite sidecars; refusing an unsafe snapshot")
    with closing(_readonly(target)) as connection:
        if connection.execute("PRAGMA journal_mode").fetchone()[0].lower() != "delete":
            raise ValueError("target must use DELETE journal mode for byte-exact restore")
        _verify_stage_schema(connection)
        connection.execute("ATTACH DATABASE ? AS stage", (source.as_uri() + "?mode=ro",))
        predicates = " AND ".join(f't."{key}" = s."{key}"' for key in _CELL_KEY_COLUMNS)
        if connection.execute(
            f"SELECT 1 FROM replay_backfill_cells t JOIN stage.replay_backfill_cells s "
            f"ON {predicates} LIMIT 1"
        ).fetchone():
            raise ValueError("stage overlaps target cell keys")


def _backup(target: Path, backup: Path) -> str:
    if backup.parent.is_symlink():
        raise ValueError("backup directory is a symlink")
    backup.parent.mkdir(parents=True, exist_ok=True)
    original_hash = _sha256(target)
    # Exclusive creation prevents accidentally overwriting an existing snapshot.
    descriptor = os.open(backup, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    os.close(descriptor)
    with closing(_readonly(target)) as original, closing(sqlite3.connect(backup)) as destination:
        original.backup(destination)
        if destination.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("backup quick_check failed")
    raw_backup = Path(str(backup) + ".raw")
    with target.open("rb") as original, raw_backup.open("xb") as destination:
        shutil.copyfileobj(original, destination)
        destination.flush()
        os.fsync(destination.fileno())
    if _sha256(target) != original_hash or _sha256(raw_backup) != original_hash:
        raise ValueError("raw backup is not byte-identical to the original target")
    return original_hash


def _restore(backup: Path, target: Path, original_hash: str) -> None:
    with backup.open("rb") as source, target.open("r+b") as destination:
        destination.seek(0)
        shutil.copyfileobj(source, destination)
        destination.truncate()
        destination.flush()
        os.fsync(destination.fileno())
    if _sha256(target) != original_hash:
        raise RuntimeError("restore failed byte-for-byte verification")


def _readback(source: Path, target: Path, manifest: dict[str, Any], result: dict[str, Any]) -> None:
    for table in _MERGE_TABLES:
        if result["added_rows"][table] != result["source_rows"][table]:
            raise ValueError(f"row increment mismatch: {table}")
        if (
            result["target_after_rows"][table] - result["target_before_rows"][table]
            != result["source_rows"][table]
        ):
            raise ValueError(f"row count mismatch: {table}")
    with closing(_readonly(target)) as connection:
        connection.execute("ATTACH DATABASE ? AS stage", (source.as_uri() + "?mode=ro",))
        for table in _MERGE_TABLES:
            if connection.execute(
                f'SELECT * FROM stage."{table}" EXCEPT SELECT * FROM main."{table}" LIMIT 1'
            ).fetchone():
                raise ValueError(f"readback rows differ: {table}")
    before = SQLiteBackfillStore(source, read_only=True)
    after = SQLiteBackfillStore(target, read_only=True)
    router = create_replay_backfill_router(after)
    progress = next(
        route.endpoint
        for route in router.routes
        if isinstance(route, APIRoute) and route.name == "progress"
    )
    api_runs = {run["run_id"] for run in after.list_runs()}
    for run_id in manifest["run_ids"]:
        if run_id not in api_runs or before.summary(run_id) != progress(run_id):
            raise ValueError(f"API readback differs for run {run_id}")


def _append_log(path: Path, record: dict[str, Any]) -> None:
    if path.is_symlink():
        raise ValueError("merge log is a symlink")
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    descriptor = os.open(path, flags, 0o600)
    original_size = os.fstat(descriptor).st_size
    try:
        data = (json.dumps(record, ensure_ascii=False, sort_keys=True) + "\n").encode()
        while data:
            written = os.write(descriptor, data)
            if written <= 0:
                raise OSError("merge log write made no progress")
            data = data[written:]
        os.fsync(descriptor)
    except BaseException:
        os.ftruncate(descriptor, original_size)
        os.fsync(descriptor)
        raise
    finally:
        os.close(descriptor)


LineageLayer = Literal["cell", "execution"]
_CELL_LINEAGE_TABLES = set(TABLES_WITH_LINEAGE - BASE_TABLES)
_EXECUTION_LINEAGE_TABLES = set(TABLES_WITH_EXECUTION_LINEAGE - TABLES_WITH_LINEAGE)
_ALL_LINEAGE_TABLES = _CELL_LINEAGE_TABLES | _EXECUTION_LINEAGE_TABLES
_ALL_LINEAGE_OBJECT_NAMES = _LINEAGE_OBJECT_NAMES | _EXECUTION_LINEAGE_OBJECT_NAMES
_LINEAGE_PREFIXES = (
    "replay_backfill_lineage",
    "replay_backfill_cell_lineage",
    "replay_backfill_execution_lineage",
)


class _LineagePreflight:
    def __init__(
        self,
        *,
        target: Path,
        status: Literal["none", "cell", "complete"],
        target_size: int,
        free_space: int,
        required_space: int,
        basic_rows: dict[str, int],
        master_objects: tuple[tuple[str, str, str, str], ...],
        objects_to_install: tuple[str, ...],
        layers_to_install: tuple[LineageLayer, ...],
    ) -> None:
        self.target = target
        self.status = status
        self.target_size = target_size
        self.free_space = free_space
        self.required_space = required_space
        self.basic_rows = basic_rows
        self.master_objects = master_objects
        self.objects_to_install = objects_to_install
        self.layers_to_install = layers_to_install


def _master_snapshot(connection: sqlite3.Connection) -> tuple[tuple[str, str, str, str], ...]:
    rows = connection.execute(
        "SELECT type,name,tbl_name,sql FROM sqlite_master "
        "WHERE type IN ('table','index','trigger','view') ORDER BY type,name"
    )
    return tuple(
        (
            cast(str, object_type),
            cast(str, name),
            cast(str, table_name),
            hashlib.sha256((sql or "").encode("utf-8")).hexdigest(),
        )
        for object_type, name, table_name, sql in rows
    )


def _basic_table_rows(connection: sqlite3.Connection) -> dict[str, int]:
    return {
        table: cast(int, connection.execute(f'SELECT COUNT(*) FROM "{table}"').fetchone()[0])
        for table in sorted(BASE_TABLES)
    }


def _has_lineage_identity(name: str, table_name: str) -> bool:
    return (
        name in _ALL_LINEAGE_OBJECT_NAMES
        or table_name in _ALL_LINEAGE_TABLES
        or name.startswith(_LINEAGE_PREFIXES)
    )


def _lineage_state(connection: sqlite3.Connection) -> Literal["none", "cell", "complete"]:
    table_names = {
        cast(str, row[0])
        for row in connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
        )
    }
    objects = tuple(
        (cast(str, row[0]), cast(str, row[1]), cast(str, row[2]))
        for row in connection.execute(
            "SELECT type,name,tbl_name FROM sqlite_master "
            "WHERE type IN ('table','index','trigger','view')"
        )
    )
    lineage_names = {
        name
        for _, name, table_name in objects
        if not name.startswith("sqlite_") and _has_lineage_identity(name, table_name)
    }

    if table_names == set(BASE_TABLES):
        SQLiteBackfillStore.verify_schema(connection)
        if lineage_names:
            raise ValueError(
                "partial lineage schema objects exist without complete lineage tables: "
                + ", ".join(sorted(lineage_names))
            )
        return "none"

    if table_names == set(TABLES_WITH_LINEAGE):
        verify_cell_lineage_schema(connection)
        if lineage_names != _LINEAGE_OBJECT_NAMES:
            raise ValueError(
                "cell lineage schema objects are incomplete or unexpected: "
                + ", ".join(sorted(lineage_names ^ _LINEAGE_OBJECT_NAMES))
            )
        return "cell"

    if table_names == set(TABLES_WITH_EXECUTION_LINEAGE):
        verify_execution_lineage_schema(connection)
        expected_names = _LINEAGE_OBJECT_NAMES | _EXECUTION_LINEAGE_OBJECT_NAMES
        if lineage_names != expected_names:
            raise ValueError(
                "execution lineage schema objects are incomplete or unexpected: "
                + ", ".join(sorted(lineage_names ^ expected_names))
            )
        return "complete"

    raise ValueError(
        "target has an unsupported or incomplete replay lineage schema "
        f"(tables: {', '.join(sorted(table_names))}; lineage objects: "
        f"{', '.join(sorted(lineage_names)) or 'none'})"
    )


def _lineage_object_types(layers: tuple[LineageLayer, ...]) -> dict[str, str]:
    types: dict[str, str] = {}
    for layer in layers:
        statements = LINEAGE_SCHEMA_DDL if layer == "cell" else EXECUTION_LINEAGE_SCHEMA_DDL
        for statement in statements:
            words = statement.strip().split()
            if len(words) < 3 or words[0].upper() != "CREATE":
                raise ValueError(f"unsupported lineage schema statement: {statement}")
            if words[1].upper() == "UNIQUE":
                object_type, name = "index", words[3]
            else:
                object_type, name = words[1].lower(), words[2]
            types[name] = object_type
    return types


def _preflight_lineage_target(
    target: Path, *, include_basic_rows: bool = False
) -> _LineagePreflight:
    require_project_database_write_ready(target)
    if not target.is_file():
        raise FileNotFoundError(f"target database is missing: {target}")
    if not os.access(target, os.W_OK):
        raise PermissionError(f"target database is not writable: {target}")
    if not os.access(target.parent, os.W_OK):
        raise PermissionError(f"target database directory is not writable: {target.parent}")
    if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
        raise ValueError("target has SQLite sidecars; refusing an unsafe snapshot")

    with closing(_readonly(target)) as connection:
        if connection.execute("PRAGMA journal_mode").fetchone()[0].lower() != "delete":
            raise ValueError("target must use DELETE journal mode for byte-exact restore")
        status = _lineage_state(connection)
        basic_rows = _basic_table_rows(connection) if include_basic_rows else {}
        master_objects = _master_snapshot(connection)

    layers: tuple[LineageLayer, ...]
    if status == "none":
        layers = ("cell", "execution")
    elif status == "cell":
        layers = ("execution",)
    else:
        layers = ()
    objects = tuple(sorted(_lineage_object_types(layers)))
    target_size = target.stat().st_size
    return _LineagePreflight(
        target=target,
        status=status,
        target_size=target_size,
        free_space=shutil.disk_usage(target.parent).free,
        required_space=2 * target_size,
        basic_rows=basic_rows,
        master_objects=master_objects,
        objects_to_install=objects,
        layers_to_install=layers,
    )


def _print_lineage_preflight(preflight: _LineagePreflight) -> None:
    print(f"Target: {preflight.target}")
    print(f"Target size: {preflight.target_size} bytes")
    print(f"Free space: {preflight.free_space} bytes")
    print(f"Required free space (2x target size): {preflight.required_space} bytes")
    print(f"Lineage status: {preflight.status}")
    if preflight.layers_to_install:
        print("不會改動任何資料列; 只會新增必要的 lineage schema marker rows")
        print(f"Install layers: {', '.join(preflight.layers_to_install)}")
        print(f"Install objects: {', '.join(preflight.objects_to_install)}")
        indexes = sorted(_expected_implicit_lineage_indexes(preflight.layers_to_install))
        print(f"SQLite-generated primary-key indexes: {', '.join(indexes)}")
    else:
        print("不會改動任何資料列")


def _expected_implicit_lineage_indexes(layers: tuple[LineageLayer, ...]) -> set[str]:
    tables: set[str] = set()
    if "cell" in layers:
        tables.add("replay_backfill_cell_lineage")
    if "execution" in layers:
        tables.add("replay_backfill_execution_lineage")
    return {f"sqlite_autoindex_{table}_1" for table in tables}


def _readback_lineage_install(
    target: Path,
    before: _LineagePreflight,
    installed_layers: tuple[LineageLayer, ...],
) -> tuple[dict[str, int], tuple[tuple[str, str, str, str], ...]]:
    with closing(_readonly(target)) as connection:
        verify_execution_lineage_schema(connection)
        after_rows = _basic_table_rows(connection)
        after_objects = _master_snapshot(connection)

    if before.basic_rows != after_rows:
        raise ValueError("basic table row counts changed during lineage installation")

    before_non_lineage = {
        (name, sql_sha256)
        for _, name, table_name, sql_sha256 in before.master_objects
        if not _has_lineage_identity(name, table_name)
    }
    after_non_lineage = {
        (name, sql_sha256)
        for _, name, table_name, sql_sha256 in after_objects
        if not _has_lineage_identity(name, table_name)
    }
    if before_non_lineage != after_non_lineage:
        raise ValueError("non-lineage sqlite_master objects changed during installation")

    added = set(after_objects) - set(before.master_objects)
    added_names = {name for _, name, _, _ in added}
    expected_named = set(_lineage_object_types(installed_layers))
    expected_names = expected_named | _expected_implicit_lineage_indexes(installed_layers)
    if added_names != expected_names:
        raise ValueError(
            "new sqlite_master objects differ from the requested lineage layers: "
            f"expected {sorted(expected_names)}, observed {sorted(added_names)}"
        )
    expected_types = _lineage_object_types(installed_layers)
    for object_type, name, table_name, _ in added:
        if name in expected_types and object_type != expected_types[name]:
            raise ValueError(f"unexpected sqlite_master type for lineage object {name}")
        if name.startswith("sqlite_autoindex_") and (
            object_type != "index" or table_name not in _ALL_LINEAGE_TABLES
        ):
            raise ValueError(f"unexpected SQLite-generated lineage object {name}")
    return after_rows, after_objects


def _install_lineage_schema(*, check_only: bool) -> int:
    root = canonical_project_root()
    registry = verify_registry(root)
    if registry.status != "OK":
        raise ValueError(f"registry verification is {registry.status}")
    target = _registered_backfill_database()
    preflight = _preflight_lineage_target(target)
    _print_lineage_preflight(preflight)

    if preflight.status == "complete":
        print("已安裝")
        return 0
    if check_only:
        if preflight.free_space < preflight.required_space:
            print("insufficient space for both backup copies", file=sys.stderr)
            return 1
        print("Preflight: ready")
        return 0

    backup = (
        root
        / "data"
        / "databases"
        / "backups"
        / (f"{target.name}.{datetime.now(UTC):%Y%m%dT%H%M%SZ}.{uuid.uuid4().hex}.sqlite3")
    )
    print(f"SQLite backup: {backup}")
    print(f"Byte restore copy: {backup}.raw")
    if not sys.stdin.isatty():
        print("interactive terminal confirmation is required", file=sys.stderr)
        return 1
    if input("Install lineage schema? [y/N] ") != "y":
        print("Cancelled")
        return 1

    lease = root / "data" / "databases" / "locks" / f"{target.name}.lease.json"
    with _lease(lease, "install-lineage-schema"), _acquire_writer_lock(target):
        verified = verify_registry(root)
        if verified.status != "OK" or verified.registry_sha256 != registry.registry_sha256:
            raise ValueError("registry changed after confirmation")
        require_project_database_write_ready(target)
        locked_preflight = _preflight_lineage_target(target, include_basic_rows=True)
        if (
            locked_preflight.status != preflight.status
            or locked_preflight.master_objects != preflight.master_objects
        ):
            raise ValueError("target lineage schema changed after confirmation")
        if locked_preflight.free_space < 2 * target.stat().st_size:
            raise ValueError("insufficient space for both backup copies")

        original_hash = _backup(target, backup)
        store = SQLiteBackfillStore(target)
        try:
            with store._open_connection(target, write=True) as connection:
                if "cell" in locked_preflight.layers_to_install:
                    install_cell_lineage_schema(connection)
                if "execution" in locked_preflight.layers_to_install:
                    install_execution_lineage_schema(connection)

            with closing(_readonly(target)) as connection:
                verify_execution_lineage_schema(connection)
            after_rows, after_objects = _readback_lineage_install(
                target,
                locked_preflight,
                locked_preflight.layers_to_install,
            )
            after_hash = _sha256(target)
            record = {
                "time_utc": datetime.now(UTC).isoformat(),
                "task_id": "install-lineage-schema",
                "operation": "install_lineage_schema",
                "target": str(target),
                "before_sha256": original_hash,
                "after_sha256": after_hash,
                "backup": str(backup),
                "byte_restore_copy": str(backup) + ".raw",
                "installed_layers": list(locked_preflight.layers_to_install),
                "basic_table_rows_before": locked_preflight.basic_rows,
                "basic_table_rows_after": after_rows,
                "basic_table_rows_unchanged": True,
                "non_lineage_objects_unchanged": True,
                "sqlite_master_objects_after": len(after_objects),
                "authorization": "interactive terminal confirmation",
            }
            _append_log(root / "data" / "databases" / "MERGE_CHANGELOG.jsonl", record)
        except BaseException:
            _restore(Path(str(backup) + ".raw"), target, original_hash)
            raise

        print(
            "Lineage schema installed; "
            f"layers: {', '.join(locked_preflight.layers_to_install)}; "
            f"backup: {backup}"
        )
    return 0


def main(argv: list[str] | None = None) -> int:
    freshness_status = check_main_freshness("msa_merge", argv)
    if freshness_status:
        return freshness_status
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--source", type=Path, help="Stage DB in project scratch")
    mode.add_argument(
        "--install-lineage-schema",
        action="store_true",
        help="Install only the replay cell and execution lineage schema",
    )
    parser.add_argument(
        "--check",
        action="store_true",
        help="Run a read-only lineage installation preflight",
    )
    args = parser.parse_args(argv)
    if args.check and not args.install_lineage_schema:
        parser.error("--check may only be used with --install-lineage-schema")
    if args.install_lineage_schema:
        try:
            return _install_lineage_schema(check_only=args.check)
        except Exception as exc:
            print(f"msa_merge: {exc}", file=sys.stderr)
            return 1
    if not sys.stdin.isatty():
        print("interactive terminal confirmation is required", file=sys.stderr)
        return 1
    assert args.source is not None
    try:
        root = canonical_project_root()
        registry = verify_registry(root)
        if registry.status != "OK":
            raise ValueError(f"registry verification is {registry.status}")
        target = _registered_backfill_database()
        require_project_database_write_ready(target)
        source = _resolve_stage_source(args.source)
        if source == target:
            raise ValueError("stage and target must differ")
        manifest_path = source.parent / "MERGE_PENDING.json"
        manifest, stage_hash, manifest_hash = _stage_info(source, manifest_path)
        _verify_store_commit(manifest["store_commit"])
        backup = (
            root
            / "data"
            / "databases"
            / "backups"
            / (f"{target.name}.{datetime.now(UTC):%Y%m%dT%H%M%SZ}.{uuid.uuid4().hex}.sqlite3")
        )
        print(
            f"Target: {target}\nStage: {source}\nRows: {json.dumps(manifest['table_rows'])}\n"
            f"SQLite backup: {backup}\nByte restore copy: {backup}.raw\n"
            f"Provenance: {json.dumps(manifest['strategies'], ensure_ascii=False)}"
        )
        if input("Continue? [y/N] ") != "y":
            print("Cancelled")
            return 1
        lease = root / "data" / "databases" / "locks" / f"{target.name}.lease.json"
        with _lease(lease, str(manifest["task_id"])), _acquire_writer_lock(target):
            verified = verify_registry(root)
            if verified.status != "OK" or verified.registry_sha256 != registry.registry_sha256:
                raise ValueError("registry changed after confirmation")
            require_project_database_write_ready(target)
            if (
                source_database_hash(source) != stage_hash
                or _sha256(manifest_path) != manifest_hash
            ):
                raise ValueError("stage or manifest changed after confirmation")
            _check_target(target, source)
            if shutil.disk_usage(target.parent).free < 2 * target.stat().st_size:
                raise ValueError("insufficient space for both backup copies")
            original_hash = _backup(target, backup)
            store = SQLiteBackfillStore(target)
            try:
                result = import_stage_database(
                    source,
                    target,
                    manifest_path=manifest_path,
                    _locked_transaction=lambda: store._open_connection(target, write=True),
                )
                _readback(source, target, manifest, result)
                if (
                    source_database_hash(source) != stage_hash
                    or _sha256(manifest_path) != manifest_hash
                ):
                    raise ValueError("stage or manifest changed before cleanup")
                record = {
                    "time_utc": datetime.now(UTC).isoformat(),
                    "task_id": manifest["task_id"],
                    "target": str(target),
                    "before_sha256": original_hash,
                    "after_sha256": _sha256(target),
                    "backup": str(backup),
                    "byte_restore_copy": str(backup) + ".raw",
                    "stage": str(source),
                    "stage_sha256": stage_hash,
                    "stage_size": source.stat().st_size,
                    "manifest": str(manifest_path),
                    "manifest_sha256": manifest_hash,
                    "manifest_size": manifest_path.stat().st_size,
                    "run_ids": manifest["run_ids"],
                    "counts": result,
                    "authorization": "interactive terminal confirmation",
                }
                _append_log(root / "data" / "databases" / "MERGE_CHANGELOG.jsonl", record)
            except BaseException:
                _restore(Path(str(backup) + ".raw"), target, original_hash)
                raise
            source.unlink()
            manifest_path.unlink()
            print(
                f"Merged successfully; backup: {backup}; added: {json.dumps(result['added_rows'])}"
            )
        return 0
    except Exception as exc:
        print(f"msa_merge: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
