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

    monkeypatch.setattr(shared, "SELECTION_SAFE_ENABLED", True)
    database = tmp_path / "source.db"
    database.write_bytes(b"database")
    cache = tmp_path / "cache.db"
    import sqlite3

    with sqlite3.connect(cache) as connection:
        connection.execute("CREATE TABLE example (value INTEGER)")
    registry = tmp_path / "database-locations.json"
    registry.write_text("{}", encoding="utf-8")
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    snapshot = shared_dir / "job.snapshot.json"
    evidence: dict[str, Any] = {
        "program": {"source.py": "hash"},
        "database": shared.source_file_identity(database),
        "database_registry_identity": shared.source_file_identity(registry),
        "database_registry_sha256": shared.stable_file_digest(registry),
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

    def unchanged(_root: Path, _source: str, _target: str, _program: dict[str, str]) -> list[str]:
        return []

    monkeypatch.setattr(shared, "compare_git_inputs", unchanged)
    assert (
        shared.check_snapshot(tmp_path, snapshot, shared_dir, "def", database, cache, registry)[0]
        == 0
    )
    database.write_bytes(b"changed!")
    assert (
        shared.check_snapshot(tmp_path, snapshot, shared_dir, "def", database, cache, registry)[0]
        == 3
    )
    snapshot.write_text("{}", encoding="utf-8")
    assert (
        shared.check_snapshot(tmp_path, snapshot, shared_dir, "def", database, cache, registry)[0]
        == 2
    )


def test_committed_program_compares_blob_contents_without_global_git_config(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    env = os.environ.copy()
    subprocess.run(["git", "init", "-q", str(tmp_path)], env=env, check=True)
    source = tmp_path / "source.py"
    source.write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", "source.py"], cwd=tmp_path, env=env, check=True)
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "-qm",
            "init",
        ],
        cwd=tmp_path,
        env=env,
        check=True,
    )
    assert shared.committed_program(tmp_path, {"source.py": shared.stable_file_digest(source)})
    source.write_text("two\n", encoding="utf-8")
    assert not shared.committed_program(tmp_path, {"source.py": shared.stable_file_digest(source)})


def test_snapshot_launcher_refuses_oversized_output(tmp_path: Path) -> None:
    import subprocess
    import sys

    driver = tmp_path / "driver.py"
    driver.write_text(
        "import argparse\n"
        "from pathlib import Path\n"
        "def main():\n"
        "    p=argparse.ArgumentParser(); p.add_argument('out',type=Path)\n"
        "    p.parse_args().out.write_text('12345')\n"
        "    return 0\n",
        encoding="utf-8",
    )
    output = tmp_path / "output.json"
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            shared.snapshot_launcher(),
            str(tmp_path),
            "4",
            str(driver),
            str(driver),
            str(output),
        ],
        capture_output=True,
        check=False,
    )
    assert result.returncode != 0
    assert not output.exists()
    assert b"snapshot write exceeds" in result.stderr


def test_shared_ranking_fails_closed_until_selection_isolation_is_proven(tmp_path: Path) -> None:
    assert shared.SELECTION_SAFE_ENABLED is False
    with pytest.raises(ValueError, match="not yet selection-bound"):
        shared.get_snapshot(tmp_path, ("BIG_LOTTO",), ("FULL",), "sample")
    assert (
        shared.check_snapshot(
            tmp_path, tmp_path / "snapshot", tmp_path, "HEAD", tmp_path, tmp_path, tmp_path
        )[0]
        == 2
    )
