from __future__ import annotations

import os
from pathlib import Path

import pytest
from tools import msa_shared_ranking as shared


def test_source_identity_detects_same_size_and_mtime_rewrite(tmp_path: Path) -> None:
    database = tmp_path / "source.db"
    database.write_bytes(b"abcdef")
    before = shared.source_file_identity(database)
    original = database.stat()
    database.write_bytes(b"ghijkl")
    os.utime(database, ns=(original.st_atime_ns, original.st_mtime_ns))
    after = shared.source_file_identity(database)
    assert before != after
    assert before["size"] == after["size"]
    assert before["mtime_ns"] == after["mtime_ns"]


def test_source_identity_rejects_sqlite_sidecars(tmp_path: Path) -> None:
    database = tmp_path / "source.db"
    database.write_bytes(b"database")
    Path(f"{database}-wal").write_bytes(b"")
    with pytest.raises(ValueError, match="sidecar"):
        shared.source_file_identity(database)


def test_content_digest_and_request_identity_change(tmp_path: Path) -> None:
    file = tmp_path / "file"
    file.write_bytes(b"first")
    first = shared.stable_file_digest(file)
    file.write_bytes(b"other")
    second = shared.stable_file_digest(file)
    assert first != second
    assert shared.changed_inputs({"file": first}, {"file": second, "added": first}) == [
        "added", "file"
    ]
    assert shared.evidence_key({"lottery": "a", "window": 50}) != shared.evidence_key(
        {"lottery": "b", "window": 50}
    )
    assert shared.evidence_key({"lottery": "a", "window": 50}) != shared.evidence_key(
        {"lottery": "a", "window": 300}
    )
