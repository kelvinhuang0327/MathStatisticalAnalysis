from __future__ import annotations

import hashlib
from pathlib import Path
from typing import cast

import pytest

from lottolab.infrastructure.persistence import snapshot


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_verify_snapshot_accepts_nested_relative_file(tmp_path: Path) -> None:
    root = tmp_path / "snapshot"
    nested = root / "nested" / "draws.csv"
    nested.parent.mkdir(parents=True)
    nested.write_text("synthetic snapshot\n", encoding="utf-8")

    snapshot.verify_snapshot(
        root,
        (snapshot.SnapshotEntry("nested/draws.csv", _sha256(nested)),),
    )


def test_verify_snapshot_keeps_hash_mismatch_error(tmp_path: Path) -> None:
    root = tmp_path / "snapshot"
    root.mkdir()
    (root / "draws.csv").write_text("synthetic snapshot\n", encoding="utf-8")

    with pytest.raises(ValueError, match="snapshot hash mismatch"):
        snapshot.verify_snapshot(
            root,
            (snapshot.SnapshotEntry("draws.csv", "0" * 64),),
        )


@pytest.mark.parametrize("relative_path", ["", "   ", None])
def test_verify_snapshot_rejects_empty_paths_before_hashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative_path: object
) -> None:
    root = tmp_path / "snapshot"
    root.mkdir()

    def fail_if_read(path: Path) -> str:
        pytest.fail(f"hash reader was called for rejected path: {path}")

    monkeypatch.setattr(snapshot, "file_sha256", fail_if_read)
    with pytest.raises(ValueError, match="snapshot entry path"):
        snapshot.verify_snapshot(
            root,
            (snapshot.SnapshotEntry(cast(str, relative_path), "0" * 64),),
        )


@pytest.mark.parametrize("relative_path", ["/outside/draws.csv", "../outside.csv"])
def test_verify_snapshot_rejects_unsafe_lexical_paths_before_hashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, relative_path: str
) -> None:
    root = tmp_path / "snapshot"
    root.mkdir()

    def fail_if_read(path: Path) -> str:
        pytest.fail(f"hash reader was called for rejected path: {path}")

    monkeypatch.setattr(snapshot, "file_sha256", fail_if_read)
    with pytest.raises(ValueError, match="snapshot entry path"):
        snapshot.verify_snapshot(root, (snapshot.SnapshotEntry(relative_path, "0" * 64),))


def test_verify_snapshot_rejects_late_duplicate_before_any_file_reads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "snapshot"
    root.mkdir()
    first_file = root / "first.txt"
    duplicate_file = root / "dup.txt"
    first_file.write_text("first synthetic file\n", encoding="utf-8")
    duplicate_file.write_text("duplicate synthetic file\n", encoding="utf-8")
    entries = (
        snapshot.SnapshotEntry("first.txt", _sha256(first_file)),
        snapshot.SnapshotEntry("dup.txt", _sha256(duplicate_file)),
        snapshot.SnapshotEntry("dup.txt", _sha256(duplicate_file)),
    )
    calls = {"file_sha256": 0, "Path.open": 0, "Path.read_bytes": 0}

    def count_hash(path: Path) -> str:
        calls["file_sha256"] += 1
        pytest.fail(f"hash function was called before duplicate rejection: {path}")

    def count_open(path: Path, *args: object, **kwargs: object) -> object:
        calls["Path.open"] += 1
        pytest.fail(f"Path.open was called before duplicate rejection: {path}")

    def count_read_bytes(path: Path) -> bytes:
        calls["Path.read_bytes"] += 1
        pytest.fail(f"Path.read_bytes was called before duplicate rejection: {path}")

    monkeypatch.setattr(snapshot, "file_sha256", count_hash)
    monkeypatch.setattr(Path, "open", count_open)
    monkeypatch.setattr(Path, "read_bytes", count_read_bytes)

    with pytest.raises(ValueError, match="duplicate snapshot entry path"):
        snapshot.verify_snapshot(root, entries)

    assert calls == {"file_sha256": 0, "Path.open": 0, "Path.read_bytes": 0}


@pytest.mark.parametrize(
    ("first_hash", "second_hash"),
    [("a" * 64, "a" * 64), ("a" * 64, "b" * 64)],
    ids=["same-hash", "different-hash"],
)
def test_verify_snapshot_rejects_duplicate_paths_with_any_hashes(
    tmp_path: Path, first_hash: str, second_hash: str
) -> None:
    root = tmp_path / "snapshot"
    root.mkdir()

    with pytest.raises(ValueError, match="duplicate snapshot entry path"):
        snapshot.verify_snapshot(
            root,
            (
                snapshot.SnapshotEntry("dup.txt", first_hash),
                snapshot.SnapshotEntry("dup.txt", second_hash),
            ),
        )


def test_verify_snapshot_rejects_paths_resolving_to_same_file(
    tmp_path: Path,
) -> None:
    root = tmp_path / "snapshot"
    root.mkdir()

    with pytest.raises(ValueError, match="duplicate snapshot entry path"):
        snapshot.verify_snapshot(
            root,
            (
                snapshot.SnapshotEntry("./dup.txt", "a" * 64),
                snapshot.SnapshotEntry("dup.txt", "a" * 64),
            ),
        )


def test_verify_snapshot_rejects_symlink_escape_before_hashing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "snapshot"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    outside_file = outside / "draws.csv"
    outside_file.write_text("synthetic outside file\n", encoding="utf-8")
    link = root / "external-link"
    try:
        link.symlink_to(outside_file)
    except (NotImplementedError, OSError) as exc:
        pytest.skip(f"symlinks are unavailable for this test: {exc}")

    def fail_if_read(path: Path) -> str:
        pytest.fail(f"hash reader was called for symlink escape: {path}")

    monkeypatch.setattr(snapshot, "file_sha256", fail_if_read)
    with pytest.raises(ValueError, match="snapshot entry path"):
        snapshot.verify_snapshot(root, (snapshot.SnapshotEntry("external-link", "0" * 64),))
