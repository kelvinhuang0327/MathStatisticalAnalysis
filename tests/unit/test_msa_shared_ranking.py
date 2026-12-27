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
        "added",
        "file",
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


def test_authentication_rejects_modified_proof() -> None:
    import hmac

    key = b"a" * 32
    proof: dict[str, Any] = {"version": 1, "evidence": {"bounds": {"POWER_LOTTO": 10}}}
    proof["tag"] = hmac.digest(key, shared.canonical_json(proof), "sha256").hex()
    assert shared.proof_authentic(proof, key)
    proof["evidence"]["bounds"]["POWER_LOTTO"] = 11
    assert not shared.proof_authentic(proof, key)


def test_publication_requires_unchanged_bounded_snapshot(tmp_path: Path) -> None:
    import json

    output = tmp_path / "job.snapshot.json"
    evidence: dict[str, Any] = {
        "database": {"inode": 123},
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
    output.write_text(json.dumps(value), encoding="utf-8")
    assert shared.publish_snapshot(tmp_path, output, evidence, "abc") == output
    proof: dict[str, Any] = json.loads(Path(f"{output}.proof.json").read_text(encoding="utf-8"))
    assert shared.proof_authentic(proof, (tmp_path / ".authentication-key").read_bytes())
    assert shared.verify_snapshot(output, proof, evidence)
    output.write_text("{}", encoding="utf-8")
    assert not shared.verify_snapshot(output, proof, evidence)


def test_check_rejects_mutated_result_and_changed_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    database = tmp_path / "source.db"
    database.write_bytes(b"database")
    cache = tmp_path / "cache.db"
    import sqlite3

    with sqlite3.connect(cache) as connection:
        connection.execute("CREATE TABLE example (value INTEGER)")
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    snapshot = shared_dir / "job.snapshot.json"
    evidence: dict[str, Any] = {
        "database": shared.source_file_identity(database),
        "exact_expectation_identity": shared.source_file_identity(cache),
        "exact_expectation_path": str(cache),
        "exact_expectation_sha256": shared.cache_database_digest(cache),
        "lotteries": ["POWER_LOTTO"],
        "windows": ["FULL"],
        "bounds": {"POWER_LOTTO": 10},
    }
    snapshot.write_text(
        json.dumps(
            {
                "rankings": {"POWER_LOTTO/FULL": []},
                "provenance": {
                    "mode": "experiment",
                    "boundary_isolation": "selection_end_only",
                    "bounds": {"POWER_LOTTO": 10},
                    "max_observed_draw_ids": {"POWER_LOTTO/FULL": "10"},
                    "fingerprints": {"POWER_LOTTO/FULL": "a" * 64},
                },
            }
        ),
        encoding="utf-8",
    )
    shared.publish_snapshot(shared_dir, snapshot, evidence, "abc")

    def unchanged(_root: Path, _source: str, _target: str) -> list[str]:
        return []

    monkeypatch.setattr(shared, "compare_git_inputs", unchanged)
    assert shared.check_snapshot(tmp_path, snapshot, shared_dir, "def", database, cache)[0] == 0
    database.write_bytes(b"changed!")
    assert shared.check_snapshot(tmp_path, snapshot, shared_dir, "def", database, cache)[0] == 3
    snapshot.write_text("{}", encoding="utf-8")
    assert shared.check_snapshot(tmp_path, snapshot, shared_dir, "def", database, cache)[0] == 2
