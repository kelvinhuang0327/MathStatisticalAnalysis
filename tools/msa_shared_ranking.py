#!/usr/bin/env python3
"""Shared, selection-bounded official-ranking snapshots."""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any, cast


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


def request_evidence(
    root: Path,
    database: Path,
    expectation_cache: Path,
    lotteries: tuple[str, ...],
    windows: tuple[str, ...],
    bounds: dict[str, int],
) -> dict[str, Any]:
    """Record request inputs for subsequent validation."""
    if not lotteries or not windows or set(bounds) != set(lotteries):
        raise ValueError("a selection bound is required for every lottery")
    if len(lotteries) != len(set(lotteries)) or len(windows) != len(set(windows)):
        raise ValueError("duplicate lottery or window")
    if any(type(bound) is not int or bound <= 0 for bound in bounds.values()):
        raise ValueError("selection bounds must be positive integers")
    return {
        "version": 1,
        "program": ranking_sources(root),
        "database": source_file_identity(database),
        "exact_expectation_sha256": stable_file_digest(expectation_cache),
        "lotteries": sorted(lotteries),
        "windows": sorted(windows),
        "bounds": bounds,
        "mode": "experiment",
    }


def verify_snapshot(
    snapshot_path: Path, proof: dict[str, Any], expected: dict[str, Any]
) -> bool:
    """Reject incomplete, changed, differently scoped or unbounded snapshots."""
    try:
        if proof.get("version") != 1 or proof.get("evidence") != expected:
            return False
        raw = snapshot_path.read_bytes()
        if proof.get("sha256") != hashlib.sha256(raw).hexdigest():
            return False
        parsed: Any = json.loads(raw)
        if not isinstance(parsed, dict):
            return False
        parsed = cast(dict[str, Any], parsed)
        provenance: Any = parsed.get("provenance")
        rankings: Any = parsed.get("rankings")
        if not isinstance(provenance, dict) or not isinstance(rankings, dict):
            return False
        provenance = cast(dict[str, Any], provenance)
        rankings = cast(dict[str, Any], rankings)
        if provenance.get("mode") != "experiment":
            return False
        if provenance.get("boundary_isolation") != "selection_end_only":
            return False
        if provenance.get("bounds") != expected["bounds"]:
            return False
        requested = {
            f"{lottery}/{window}"
            for lottery in expected["lotteries"]
            for window in expected["windows"]
        }
        if set(rankings) != requested:
            return False
        observed: Any = provenance.get("max_observed_draw_ids")
        fingerprints: Any = provenance.get("fingerprints")
        if not isinstance(observed, dict) or set(cast(dict[str, Any], observed)) != requested:
            return False
        if not isinstance(fingerprints, dict) or set(cast(dict[str, Any], fingerprints)) != requested:
            return False
        observed = cast(dict[str, Any], observed)
        fingerprints = cast(dict[str, Any], fingerprints)
        for name in requested:
            lottery = name.split("/", 1)[0]
            draw = observed[name]
            if draw is not None and (
                not isinstance(draw, str)
                or not draw.isascii()
                or not draw.isdigit()
                or not 0 < int(draw) <= expected["bounds"][lottery]
            ):
                return False
            if not isinstance(rankings[name], list):
                return False
            digest = fingerprints[name]
            if not isinstance(digest, str) or len(digest) != 64:
                return False
            int(digest, 16)
        return True
    except (OSError, ValueError, TypeError, KeyError):
        return False
