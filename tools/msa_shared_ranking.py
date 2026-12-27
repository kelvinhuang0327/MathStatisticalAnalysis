#!/usr/bin/env python3
"""Shared, selection-bounded official-ranking snapshots."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any


def stable_file_digest(path: Path) -> str:
    """Hash one stable regular file; reject changes observed while it is read."""
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"not a regular, non-symlink file: {path}")
    with path.open("rb") as stream:
        before = os.fstat(stream.fileno())
        digest = hashlib.sha256()
        while block := stream.read(1024 * 1024):
            digest.update(block)
        after = os.fstat(stream.fileno())
    current = path.stat()
    def identity(value: os.stat_result) -> tuple[int, int, int, int, int]:
        return (value.st_dev, value.st_ino, value.st_size, value.st_mtime_ns, value.st_ctime_ns)
    if identity(before) != identity(after) or identity(after) != identity(current):
        raise ValueError(f"file changed while hashing: {path}")
    return digest.hexdigest()


def canonical_json(value: Any) -> bytes:
    normalized: Any = json.loads(json.dumps(value, allow_nan=False))
    return json.dumps(normalized, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def ranking_sources(root: Path) -> dict[str, str]:
    """Fingerprint the ranking import closure and the executable snapshot driver."""
    from lottolab.infrastructure.persistence.official_ranking_result_cache import (
        ranking_program_files,
    )

    root = root.resolve(strict=True)
    selected = set(ranking_program_files(root))
    selected.add(root / "tools" / "msa_ranking_acceptance.py")
    result: dict[str, str] = {}
    for item in sorted(selected):
        relative = item.relative_to(root).as_posix()
        result[relative] = stable_file_digest(item)
    return result


def changed_inputs(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """List changed, added and removed inputs without hiding missing files."""
    return sorted(key for key in before.keys() | after.keys() if before.get(key) != after.get(key))


def source_file_identity(path: Path) -> dict[str, int | str]:
    """Identify a source without opening the formal database for reading."""
    resolved = path.resolve(strict=True)
    if path.is_symlink() or not resolved.is_file():
        raise ValueError(f"database must be a regular, non-symlink file: {path}")
    for suffix in ("-wal", "-shm", "-journal"):
        sidecar = Path(f"{resolved}{suffix}")
        if sidecar.exists() or sidecar.is_symlink():
            raise ValueError(f"database has a SQLite sidecar: {sidecar}")
    stat = resolved.stat()
    return {
        "path": str(resolved),
        "device": stat.st_dev,
        "inode": stat.st_ino,
        "size": stat.st_size,
        "mtime_ns": stat.st_mtime_ns,
        "ctime_ns": stat.st_ctime_ns,
    }


def evidence_key(value: dict[str, Any]) -> str:
    """Name a request from its entire normalized evidence record."""
    return hashlib.sha256(canonical_json(value)).hexdigest()
