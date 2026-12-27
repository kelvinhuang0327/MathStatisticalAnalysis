from __future__ import annotations

import os
from pathlib import Path
from typing import Any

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


def test_snapshot_checks_scope_bounds_and_integrity(tmp_path: Path) -> None:
    import hashlib
    import json

    snapshot = tmp_path / "snapshot.json"
    evidence = {
        "lotteries": ["POWER_LOTTO"],
        "windows": ["FULL"],
        "bounds": {"POWER_LOTTO": 10},
    }
    value: dict[str, Any] = {
        "rankings": {"POWER_LOTTO/FULL": []},
        "provenance": {
            "mode": "experiment",
            "boundary_isolation": "selection_end_only",
            "bounds": {"POWER_LOTTO": 10},
            "max_observed_draw_ids": {"POWER_LOTTO/FULL": "10"},
            "fingerprints": {"POWER_LOTTO/FULL": "a" * 64},
        },
    }
    snapshot.write_text(json.dumps(value), encoding="utf-8")
    proof = {
        "version": 1,
        "evidence": evidence,
        "sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(),
    }
    assert shared.verify_snapshot(snapshot, proof, evidence)
    assert not shared.verify_snapshot(snapshot, proof, {**evidence, "windows": ["RECENT_50"]})
    snapshot.write_text(snapshot.read_text(encoding="utf-8")[:-1], encoding="utf-8")
    assert not shared.verify_snapshot(snapshot, proof, evidence)
    value["provenance"]["max_observed_draw_ids"]["POWER_LOTTO/FULL"] = "11"
    snapshot.write_text(json.dumps(value), encoding="utf-8")
    proof["sha256"] = hashlib.sha256(snapshot.read_bytes()).hexdigest()
    assert not shared.verify_snapshot(snapshot, proof, evidence)
