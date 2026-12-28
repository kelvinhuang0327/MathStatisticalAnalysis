from __future__ import annotations

import os
from pathlib import Path
from typing import Any, cast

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
        "selection_safe": True,
        "snapshot_identity": shared.snapshot_identity(snapshot),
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
    proof["snapshot_identity"] = shared.snapshot_identity(snapshot)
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

    shared_dir = tmp_path / "shared"
    pending = tmp_path / "pending"
    shared_dir.mkdir()
    pending.mkdir()
    stage = pending / "job"
    stage.mkdir()
    output = stage / "snapshot.json"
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
    output = shared.publish_snapshot(shared_dir, output, evidence, "abc")
    proof: dict[str, Any] = json.loads(Path(f"{output}.proof.json").read_text(encoding="utf-8"))
    assert shared.proof_authentic(proof, (shared_dir / ".authentication-key").read_bytes())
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
    engine = tmp_path / "tools/msa_shared_ranking.py"
    engine.parent.mkdir()
    engine.write_text("engine", encoding="utf-8")
    registry = tmp_path / "database-locations.json"
    registry.write_text("{}", encoding="utf-8")
    shared_dir = tmp_path / "shared"
    shared_dir.mkdir()
    pending = tmp_path / "pending"
    pending.mkdir()
    stage = pending / "job"
    stage.mkdir()
    snapshot = stage / "snapshot.json"
    evidence: dict[str, Any] = {
        "program": {"source.py": "hash"},
        "engine_source_sha256": shared.stable_file_digest(engine),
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
    snapshot = shared.publish_snapshot(shared_dir, snapshot, evidence, "abc")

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


@pytest.mark.parametrize("changed_index", [0, 1])
def test_program_identity_uses_index_metadata_without_reading_inputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, changed_index: int
) -> None:
    import re
    import subprocess

    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    env = os.environ.copy()
    subprocess.run(["git", "init", "-q", str(tmp_path)], env=env, check=True)
    files = (
        "src/lottolab/unsafe_future.json",
        "config/example.json",
        "tools/msa_ranking_acceptance.py",
        "tests/fixtures/legacy/p600b/strategy_catalog.json",
    )
    for name in files:
        item = tmp_path / name
        item.parent.mkdir(parents=True, exist_ok=True)
        item.write_text("one\n", encoding="utf-8")
    subprocess.run(["git", "add", *files], cwd=tmp_path, env=env, check=True)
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
    original_open = Path.open
    protected = tmp_path / files[changed_index]

    def guarded_open(path: Path, *args: Any, **kwargs: Any) -> Any:
        if path == protected:
            raise AssertionError("protected file was opened")
        return cast(Any, original_open)(path, *args, **kwargs)

    original_run = subprocess.run

    def cross_volume_index(
        command: list[str], *args: Any, **kwargs: Any
    ) -> subprocess.CompletedProcess[bytes]:
        result = cast(
            subprocess.CompletedProcess[bytes], original_run(command, *args, **kwargs)
        )
        if command[1:3] != ["ls-files", "--stage"]:
            return result
        output = re.sub(rb"(?m)(  dev: )\d+", rb"\g<1>0", result.stdout)
        return subprocess.CompletedProcess(
            result.args, result.returncode, stdout=output, stderr=result.stderr
        )

    with monkeypatch.context() as guard:
        guard.setattr(Path, "open", guarded_open)
        guard.setattr(subprocess, "run", cross_volume_index)
        program = shared.ranking_sources(tmp_path)
        assert shared.committed_program(tmp_path, program)
    old = protected.stat()
    protected.write_text("two\n", encoding="utf-8")
    os.utime(protected, ns=(old.st_atime_ns, old.st_mtime_ns))
    with pytest.raises(ValueError, match="unchanged input"):
        shared.ranking_sources(tmp_path)


def _fake_launcher_tree(tmp_path: Path, *, attempt_future_read: bool = False) -> tuple[Path, Path]:
    package = tmp_path / "src/lottolab/application"
    package.mkdir(parents=True)
    (package.parent / "__init__.py").write_text("", encoding="utf-8")
    (package / "__init__.py").write_text("", encoding="utf-8")
    unsafe = tmp_path / "src/lottolab/strategies/data/future.json"
    unsafe.parent.mkdir(parents=True)
    unsafe.write_text("protected", encoding="utf-8")
    attempt = (
        f"    try:\n        open({str(unsafe)!r}).read()\n"
        "    except PermissionError:\n        pass\n"
        if attempt_future_read
        else ""
    )
    (package / "replay_strategy_inventory.py").write_text(
        "class Lottery:\n    value='BIG_LOTTO'\n"
        "def load_replay_strategy_inventory():\n"
        + attempt
        + "    _historical_evidence(None)\n"
        + "    _add_exact_native_artifact({(Lottery(),'a','v'):None},None)\n"
        + "    return type('Inventory', (), {'items': []})()\n"
        + "def _historical_evidence(_): raise AssertionError('unsafe original called')\n"
        + "def _add_exact_native_artifact(*_): raise AssertionError('unsafe original called')\n",
        encoding="utf-8",
    )
    (package / "replay_official_ranking.py").write_text(
        "class Geometry:\n    def cache_info(self): return 'fake'\n"
        "_geometry_probability=Geometry()\n"
        "def _persistent_exact_expectation(*args, **kwargs): return None\n",
        encoding="utf-8",
    )
    holdout = package / "holdout"
    holdout.mkdir()
    (holdout / "__init__.py").write_text("", encoding="utf-8")
    (holdout / "promotion.py").write_text(
        "def selection_upper_bound(_): return 10\n", encoding="utf-8"
    )
    persistence = package.parent / "infrastructure/persistence"
    persistence.mkdir(parents=True)
    (persistence.parent / "__init__.py").write_text("", encoding="utf-8")
    (persistence / "__init__.py").write_text("", encoding="utf-8")
    (persistence / "replay_backfill_lineage.py").write_text(
        "def resolve_execution_lineage_groups(_): return ()\n", encoding="utf-8"
    )
    driver = tmp_path / "tools/driver.py"
    driver.parent.mkdir()
    driver.write_text(
        "import argparse, os, subprocess\nfrom pathlib import Path\n"
        "def take_strict_snapshot():\n"
        "    return {'provenance':{}, 'rankings':{'BIG_LOTTO/FULL':["
        "{'strategy_id':'a','strategy_version':'v'}]}}\n"
        "def main():\n"
        "    assert os.environ['LOTTOLAB_OFFICIAL_RANKING_SUMMARY_DISABLE'] == '1'\n"
        "    p=argparse.ArgumentParser(); p.add_argument('--db')\n"
        "    p.add_argument('--out',type=Path)\n"
        "    subprocess.run(['git', 'check-ignore', '-q', '--', '/nonexistent'], "
        "stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)\n"
        "    take_strict_snapshot(); p.parse_args().out.write_text('12345')\n"
        "    return 0\n",
        encoding="utf-8",
    )
    return driver, tmp_path / "src"


def test_snapshot_launcher_refuses_oversized_output(tmp_path: Path) -> None:
    import subprocess
    import sys

    driver, source = _fake_launcher_tree(tmp_path)
    output = tmp_path / ".task-data/_scratch/output.json"
    output.parent.mkdir(parents=True)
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
            "--db",
            str(output.parent / "clone.sqlite3"),
            "--out",
            str(output),
        ],
        capture_output=True,
        check=False,
        env={
            **os.environ,
            "PYTHONPATH": str(source),
            "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB": str(tmp_path / "cache.db"),
        },
    )
    assert result.returncode != 0
    assert not output.exists()
    assert b"snapshot write exceeds" in result.stderr


def test_snapshot_launcher_blocks_future_data_even_if_caught(tmp_path: Path) -> None:
    import subprocess
    import sys

    driver, source = _fake_launcher_tree(tmp_path, attempt_future_read=True)
    output = tmp_path / ".task-data/_scratch/output.json"
    output.parent.mkdir(parents=True)
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            shared.snapshot_launcher(),
            str(tmp_path),
            "100",
            str(driver),
            str(driver),
            "--db",
            str(output.parent / "clone.sqlite3"),
            "--out",
            str(output),
        ],
        capture_output=True,
        check=False,
        env={
            **os.environ,
            "PYTHONPATH": str(source),
            "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB": str(tmp_path / "cache.db"),
        },
    )
    assert result.returncode != 0
    assert not output.exists()
    assert b"selection-isolation blocked packaged evidence" in result.stderr


def test_snapshot_launcher_rejects_post_selection_execution_version(tmp_path: Path) -> None:
    import subprocess
    import sys

    driver, source = _fake_launcher_tree(tmp_path)
    lineage = source / "lottolab/infrastructure/persistence/replay_backfill_lineage.py"
    lineage.write_text(
        "from types import SimpleNamespace\n"
        "def resolve_execution_lineage_groups(_):\n"
        "    return (SimpleNamespace(cohort_key=('BIG_LOTTO','a','v'), "
        "observed_execution_versions=('before','after')), )\n",
        encoding="utf-8",
    )
    driver.write_text(
        "from lottolab.infrastructure.persistence import replay_backfill_lineage as lineage\n"
        "def take_strict_snapshot(): return {}\n"
        "def main():\n"
        "    class Connection:\n"
        "        def execute(self, *args): return [('BIG_LOTTO','a','v','before')]\n"
        "    lineage.resolve_execution_lineage_groups(Connection())\n"
        "    return 0\n",
        encoding="utf-8",
    )
    output = tmp_path / ".task-data/_scratch/output.json"
    output.parent.mkdir(parents=True)
    result = subprocess.run(
        [sys.executable, "-B", "-c", shared.snapshot_launcher(), str(tmp_path), "100",
         str(driver), str(driver), "--db", str(output.parent / "clone.sqlite3"),
         "--out", str(output), "--lottery", "BIG_LOTTO"],
        capture_output=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(source),
             "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB": str(tmp_path / "cache.db")},
    )
    assert result.returncode != 0
    assert b"execution lineage depends on post-selection records" in result.stderr


def test_snapshot_launcher_rejects_unguarded_child_process(tmp_path: Path) -> None:
    import subprocess
    import sys

    driver, source = _fake_launcher_tree(tmp_path)
    driver.write_text(
        "import subprocess, sys\n"
        "def take_strict_snapshot(): return {}\n"
        "def main():\n"
        "    subprocess.run([sys.executable, '-c', 'pass'], check=True)\n"
        "    return 0\n",
        encoding="utf-8",
    )
    output = tmp_path / ".task-data/_scratch/output.json"
    output.parent.mkdir(parents=True)
    result = subprocess.run(
        [sys.executable, "-B", "-c", shared.snapshot_launcher(), str(tmp_path), "100",
         str(driver), str(driver), "--db", str(output.parent / "clone.sqlite3"),
         "--out", str(output)],
        capture_output=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(source),
             "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB": str(tmp_path / "cache.db")},
    )
    assert result.returncode != 0
    assert b"unverified child process" in result.stderr


def test_shared_ranking_selection_isolation_is_enabled_after_real_trial() -> None:
    assert shared.SELECTION_SAFE_ENABLED is True


def test_worker_passes_selection_bounds_to_ranking_driver(tmp_path: Path) -> None:
    arguments = shared.snapshot_scope_arguments(
        tmp_path / "gate-managed-boundaries.json", ("POWER_LOTTO",), ("RECENT_50",)
    )
    assert arguments == [
        "--selection-bounds",
        str(tmp_path / "gate-managed-boundaries.json"),
        "--lottery",
        "POWER_LOTTO",
        "--window",
        "RECENT_50",
    ]


def test_retention_evicts_only_authenticated_older_versions(tmp_path: Path) -> None:
    import json

    shared_dir = tmp_path / "shared"
    pending = tmp_path / "pending"
    shared_dir.mkdir()
    pending.mkdir()
    evidence: dict[str, Any] = {
        "database": {"inode": 1},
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
    saved: list[Path] = []
    for version in (1, 2, 3):
        evidence["database"] = {"inode": version}
        stage = pending / f"job{version}"
        stage.mkdir()
        staged = stage / "snapshot.json"
        staged.write_text(json.dumps(value), encoding="utf-8")
        saved.append(shared.publish_snapshot(shared_dir, staged, evidence, "abc"))
    assert not saved[0].exists()
    assert not Path(f"{saved[0]}.proof.json").exists()
    assert all(path.exists() for path in saved[1:])


def test_retention_refuses_to_remove_manually_changed_files(tmp_path: Path) -> None:
    import json

    shared_dir = tmp_path / "shared"
    pending = tmp_path / "pending"
    shared_dir.mkdir()
    pending.mkdir()
    evidence: dict[str, Any] = {
        "database": {"inode": 1},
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
    stage = pending / "one"
    stage.mkdir()
    staged = stage / "snapshot.json"
    staged.write_text(json.dumps(value), encoding="utf-8")
    saved = shared.publish_snapshot(shared_dir, staged, evidence, "abc")
    saved.write_text("manually changed", encoding="utf-8")
    stage = pending / "two"
    stage.mkdir()
    staged = stage / "snapshot.json"
    staged.write_text(json.dumps(value), encoding="utf-8")
    evidence["database"] = {"inode": 2}
    with pytest.raises(ValueError, match="cannot be verified"):
        shared.publish_snapshot(shared_dir, staged, evidence, "abc")
    assert saved.read_text(encoding="utf-8") == "manually changed"
    assert staged.exists()


def test_snapshot_launcher_rejects_unproven_display_names(tmp_path: Path) -> None:
    import subprocess
    import sys

    driver, source = _fake_launcher_tree(tmp_path)
    driver.write_text(
        driver.read_text(encoding="utf-8").replace("'strategy_id':'a'", "'strategy_id':'missing'"),
        encoding="utf-8",
    )
    output = tmp_path / ".task-data/_scratch/output.json"
    output.parent.mkdir(parents=True)
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            shared.snapshot_launcher(),
            str(tmp_path),
            "100",
            str(driver),
            str(driver),
            "--db",
            str(output.parent / "clone.sqlite3"),
            "--out",
            str(output),
        ],
        capture_output=True,
        check=False,
        env={
            **os.environ,
            "PYTHONPATH": str(source),
            "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB": str(tmp_path / "cache.db"),
        },
    )
    assert result.returncode != 0
    assert b"display name has unverified source" in result.stderr
    assert not output.exists()


def test_snapshot_launcher_allows_proven_bounded_identity(tmp_path: Path) -> None:
    import shutil
    import subprocess
    import sys

    if shutil.disk_usage(tmp_path).free < 3 * 1024**3 + 1024:
        pytest.skip("snapshot writer requires at least 3 GiB of free space")
    driver, source = _fake_launcher_tree(tmp_path)
    output = tmp_path / ".task-data/_scratch/output.json"
    output.parent.mkdir(parents=True)
    result = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            shared.snapshot_launcher(),
            str(tmp_path),
            "100",
            str(driver),
            str(driver),
            "--db",
            str(output.parent / "clone.sqlite3"),
            "--out",
            str(output),
        ],
        capture_output=True,
        check=False,
        env={
            **os.environ,
            "PYTHONPATH": str(source),
            "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB": str(tmp_path / "cache.db"),
        },
    )
    assert result.returncode == 0, result.stderr.decode()
    assert output.read_text(encoding="utf-8") == "12345"


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("program", {"changed": "blob"}),
        ("exclusions", "changed"),
        ("exact_expectation_sha256", "changed"),
        ("lotteries", ["DAILY_539"]),
        ("windows", ["RECENT_50"]),
        ("bounds", {"POWER_LOTTO": 9}),
    ],
)
def test_every_snapshot_scope_field_is_required(
    tmp_path: Path, field: str, replacement: Any
) -> None:
    import hashlib
    import json

    path = tmp_path / "snapshot.json"
    evidence: dict[str, Any] = {
        "program": {"original": "blob"},
        "exclusions": "original",
        "exact_expectation_sha256": "original",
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
    path.write_text(json.dumps(value), encoding="utf-8")
    proof = {
        "version": 1,
        "selection_safe": True,
        "snapshot_identity": shared.snapshot_identity(path),
        "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
        "evidence": evidence,
    }
    assert shared.verify_snapshot(path, proof, evidence)
    changed = {**evidence, field: replacement}
    assert not shared.verify_snapshot(path, proof, changed)


def test_nested_future_draw_is_rejected() -> None:
    assert shared.bounded_row({"nested": {"target_ids": ["1", "10"]}}, 10)
    assert not shared.bounded_row({"nested": {"target_ids": ["1", "11"]}}, 10)


@pytest.mark.parametrize("termination_state", ["stopped", "failed"])
def test_two_waiters_share_job_and_resume_after_producer_stops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, termination_state: str
) -> None:
    import hashlib
    import json
    import subprocess
    import sys
    import threading
    import time
    from types import SimpleNamespace

    import lottolab
    from lottolab.infrastructure.persistence import project_database_paths

    monkeypatch.setattr(shared, "SELECTION_SAFE_ENABLED", True)
    monkeypatch.setattr(lottolab, "__file__", str(tmp_path / "src/lottolab/__init__.py"))
    monkeypatch.setenv("PYTHONPATH", str(tmp_path / "src"))
    for name in tuple(os.environ):
        if name.startswith("LOTTOLAB_"):
            monkeypatch.delenv(name, raising=False)

    def fake_root() -> Path:
        return tmp_path

    def fake_environment(_env: Any) -> dict[str, str]:
        return {
            "LOTTOLAB_REPLAY_BACKFILL_DB": str(tmp_path / "source.db"),
            "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB": str(tmp_path / "cache.db"),
        }

    evidence: dict[str, Any] = {"program": {"path": "blob"}}

    def fake_inputs(
        _root: Path, _lotteries: tuple[str, ...], _windows: tuple[str, ...]
    ) -> tuple[dict[str, Any], Path, Path, Path]:
        return evidence, tmp_path / "source.db", tmp_path / "cache.db", tmp_path

    def fake_commit(_root: Path, _name: str) -> str:
        return "commit"

    def fake_digest(_path: Path) -> str:
        return hashlib.sha256(b"engine").hexdigest()

    marker = tmp_path / "result.json"

    def fake_lookup(*_args: Any) -> Path | None:
        return marker if marker.exists() else None

    def fake_disk_usage(_path: Any) -> Any:
        return SimpleNamespace(free=10 * 1024**3)

    monkeypatch.setattr(project_database_paths, "canonical_project_root", fake_root)
    monkeypatch.setattr(project_database_paths, "project_database_environment", fake_environment)
    monkeypatch.setattr(shared, "bounded_inputs", fake_inputs)
    monkeypatch.setattr(shared, "resolved_commit", fake_commit)
    monkeypatch.setattr(shared, "stable_file_digest", fake_digest)
    monkeypatch.setattr(shared, "find_cached_snapshot", fake_lookup)
    monkeypatch.setattr("shutil.disk_usage", fake_disk_usage)
    first_submitted = threading.Event()
    second_submitted = threading.Event()
    release_checked = threading.Event()
    allow_release = threading.Event()
    producer: list[subprocess.Popen[bytes]] = []
    jobs: dict[str, str] = {}
    submissions: list[str] = []
    errors: list[BaseException] = []
    results: list[Path] = []

    def fake_release(_root: Path, _task: str, _name: str) -> bool:
        release_checked.set()
        return allow_release.is_set()

    monkeypatch.setattr(shared, "release_abandoned_clone", fake_release)

    def fake_run(command: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if command[0] == "git":
            return subprocess.CompletedProcess(command, 0, b"engine", b"")
        if "submit" in command:
            name = command[command.index("--name") + 1]
            submissions.append(name)
            jobs[name] = "queued"
            if len(submissions) == 1:
                producer.append(
                    subprocess.Popen([sys.executable, "-B", "-c", "import time; time.sleep(60)"])
                )
                first_submitted.set()
            else:
                marker.write_text("complete", encoding="utf-8")
                jobs[name] = "succeeded"
                second_submitted.set()
            return subprocess.CompletedProcess(command, 0, "", "")
        if "status" in command:
            name = command[command.index("--name") + 1]
            if producer and producer[0].poll() is not None and name == submissions[0]:
                jobs[name] = termination_state
            response = {"state": jobs[name], "exit_code": -9 if jobs[name] == "failed" else -15}
            return subprocess.CompletedProcess(command, 0, json.dumps(response), "")
        raise AssertionError("unexpected subprocess")

    monkeypatch.setattr(subprocess, "run", fake_run)

    def client() -> None:
        try:
            results.append(shared.get_snapshot(tmp_path, ("POWER_LOTTO",), ("FULL",), "task"))
        except BaseException as exc:
            errors.append(exc)

    first = threading.Thread(target=client)
    second = threading.Thread(target=client)
    first.start()
    try:
        assert first_submitted.wait(10), errors
        second.start()
        time.sleep(0.5)
        assert len(submissions) == 1
        producer[0].terminate()
        producer[0].wait(timeout=5)
        assert release_checked.wait(10)
        assert len(submissions) == 1
        allow_release.set()
        assert second_submitted.wait(10)
        first.join(timeout=10)
        second.join(timeout=10)
        assert not errors
        assert len(submissions) == 2
        assert results == [marker, marker]
    finally:
        if producer and producer[0].poll() is None:
            producer[0].terminate()
            producer[0].wait(timeout=5)
        first.join(timeout=5)
        if second.ident is not None:
            second.join(timeout=5)


def test_abandoned_clone_waits_for_child_and_worker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import json

    pending = tmp_path / ".task-data/_scratch/shared-ranking-pending"
    pending.mkdir(parents=True)
    (pending / "work.child.json").write_text(
        json.dumps({"pid": 123, "worker_pid": 456}), encoding="utf-8"
    )
    def worker_alive(pid: int) -> bool:
        return pid == 456

    def nobody_alive(_pid: int) -> bool:
        return False

    monkeypatch.setattr(shared, "_alive", worker_alive)
    assert not shared.release_abandoned_clone(tmp_path, "task", "work")
    monkeypatch.setattr(shared, "_alive", nobody_alive)
    assert shared.release_abandoned_clone(tmp_path, "task", "work")


def test_calculation_lock_remains_held_by_child_after_parent_closes_fd(tmp_path: Path) -> None:
    import fcntl
    import subprocess
    import sys

    key = "a" * 64
    fd = os.open(tmp_path / f".calculation-{key}.lock", os.O_CREAT | os.O_RDWR, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    child = subprocess.Popen(
        [sys.executable, "-B", "-c", "import time; time.sleep(60)"], pass_fds=(fd,)
    )
    os.close(fd)
    try:
        assert shared.calculation_busy(tmp_path, key)
    finally:
        child.terminate()
        child.wait(timeout=10)
    assert not shared.calculation_busy(tmp_path, key)


def test_child_signal_is_distinct_from_calculation_error() -> None:
    import subprocess

    with pytest.raises(shared.CalculationInterrupted) as interrupted:
        shared.require_successful_child(-9, ["worker"])
    assert interrupted.value.signal_number == 9
    with pytest.raises(subprocess.CalledProcessError):
        shared.require_successful_child(1, ["worker"])
    shared.require_successful_child(0, ["worker"])


def test_child_does_not_start_without_parent_handshake(tmp_path: Path) -> None:
    import subprocess
    import sys

    driver, source = _fake_launcher_tree(tmp_path)
    output = tmp_path / ".task-data/_scratch/output.json"
    output.parent.mkdir(parents=True)
    result = subprocess.run(
        [sys.executable, "-B", "-c", shared.snapshot_launcher(), str(tmp_path), "100",
         str(driver), str(driver), "--db", str(output.parent / "clone.sqlite3"),
         "--out", str(output)],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(source),
             "LOTTOLAB_EXACT_EXPECTATION_CACHE_DB": str(tmp_path / "cache.db"),
             "MSA_RANKING_CHILD_HANDSHAKE": "1"},
    )
    assert result.returncode != 0
    assert b"parent did not authorize start" in result.stderr
    assert not output.exists()


def test_changed_runtime_dependency_rejects_snapshot(tmp_path: Path) -> None:
    import hashlib
    import json
    import sys

    dependency = tmp_path / "dependency.py"
    dependency.write_text("before", encoding="utf-8")
    metadata = dependency.stat()
    identity = [
        metadata.st_dev,
        metadata.st_ino,
        metadata.st_size,
        metadata.st_mtime_ns,
        metadata.st_ctime_ns,
    ]
    evidence: dict[str, Any] = {
        "requires_environment": True,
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
            "runtime": [sys.implementation.name, sys.version],
            "external_dependencies": {str(dependency): identity},
        },
    }
    snapshot = tmp_path / "snapshot.json"
    snapshot.write_text(json.dumps(value), encoding="utf-8")
    proof = {
        "version": 1,
        "selection_safe": True,
        "snapshot_identity": shared.snapshot_identity(snapshot),
        "sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(),
        "evidence": evidence,
    }
    assert shared.verify_snapshot(snapshot, proof, evidence)
    dependency.write_text("change", encoding="utf-8")
    os.utime(dependency, ns=(metadata.st_atime_ns, metadata.st_mtime_ns))
    assert not shared.verify_snapshot(snapshot, proof, evidence)


@pytest.mark.parametrize("omitted", ["program", "exact_expectation_sha256", "engine_source_sha256"])
def test_three_missing_identity_comparisons_are_caught(tmp_path: Path, omitted: str) -> None:
    import hashlib
    import json

    snapshot = tmp_path / "snapshot.json"
    evidence: dict[str, Any] = {
        "program": {"old": "oid"},
        "exact_expectation_sha256": "old",
        "engine_source_sha256": "old",
        "lotteries": ["POWER_LOTTO"],
        "windows": ["FULL"],
        "bounds": {"POWER_LOTTO": 10},
    }
    result: dict[str, Any] = {
        "rankings": {"POWER_LOTTO/FULL": []},
        "provenance": {
            "mode": "experiment",
            "boundary_isolation": "selection_end_only",
            "bounds": {"POWER_LOTTO": 10},
            "max_observed_draw_ids": {"POWER_LOTTO/FULL": "10"},
            "fingerprints": {"POWER_LOTTO/FULL": "a" * 64},
        },
    }
    snapshot.write_text(json.dumps(result), encoding="utf-8")
    proof: dict[str, Any] = {
        "version": 1,
        "selection_safe": True,
        "snapshot_identity": shared.snapshot_identity(snapshot),
        "sha256": hashlib.sha256(snapshot.read_bytes()).hexdigest(),
        "evidence": evidence,
    }
    changed = {**evidence, omitted: "new"}
    assert not shared.verify_snapshot(snapshot, proof, changed)

    def mutant_omits_check() -> bool:
        normalized = {**changed, omitted: evidence[omitted]}
        return shared.verify_snapshot(snapshot, proof, normalized)

    with pytest.raises(AssertionError):
        assert not mutant_omits_check()
