"""Hash-pinned snapshot intake from the legacy system.

The legacy repo (~/Kelvin-WorkSpace/LotteryNew) is never written or imported.
It exports files; we verify every file against a committed manifest before
use. Payloads live under data/ (gitignored); manifests under data/manifests/
are committed. Populated for real in migration batch 3.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import TypeGuard


@dataclass(frozen=True, slots=True)
class SnapshotEntry:
    relative_path: str
    sha256: str


def file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _is_non_empty_relative_path(relative_path: object) -> TypeGuard[str]:
    return isinstance(relative_path, str) and bool(relative_path.strip())


def _snapshot_entry_path(root: Path, relative_path: str) -> Path:
    if not _is_non_empty_relative_path(relative_path):
        raise ValueError("snapshot entry path must be a non-empty relative path")

    entry_path = Path(relative_path)
    if entry_path.is_absolute() or ".." in entry_path.parts:
        raise ValueError("snapshot entry path must remain within the snapshot root")

    resolved_root = root.resolve()
    resolved_path = (resolved_root / entry_path).resolve()
    if not resolved_path.is_relative_to(resolved_root):
        raise ValueError("snapshot entry path must remain within the snapshot root")
    return resolved_path


def verify_snapshot(root: Path, entries: tuple[SnapshotEntry, ...]) -> None:
    """Raise ValueError on the first hash mismatch; silence means verified."""
    validated_entries: list[tuple[SnapshotEntry, Path]] = []
    seen_paths: set[Path] = set()
    for entry in entries:
        entry_path = _snapshot_entry_path(root, entry.relative_path)
        if entry_path in seen_paths:
            raise ValueError(f"duplicate snapshot entry path: {entry.relative_path}")
        seen_paths.add(entry_path)
        validated_entries.append((entry, entry_path))

    for entry, entry_path in validated_entries:
        actual = file_sha256(entry_path)
        if actual != entry.sha256:
            raise ValueError(
                f"snapshot hash mismatch for {entry.relative_path}: "
                f"expected {entry.sha256}, got {actual}"
            )
