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
from typing import Any, cast

from fastapi.routing import APIRoute

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lottolab.infrastructure.persistence.database_registry import verify_registry
from lottolab.infrastructure.persistence.project_database_paths import (
    canonical_project_root,
    require_project_database_write_ready,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True, help="Stage DB in project scratch")
    args = parser.parse_args(argv)
    if not sys.stdin.isatty():
        print("interactive terminal confirmation is required", file=sys.stderr)
        return 1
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
