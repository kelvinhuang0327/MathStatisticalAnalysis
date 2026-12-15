from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import shutil
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import cast

import pytest
from tools import msa_acceptance_on_clone as cli
from tools import msa_scratch_clone_guard as guard


@pytest.fixture
def setup_project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    root = tmp_path / "project"
    directory = root / "data" / "databases"
    locks = directory / "locks"
    locks.mkdir(parents=True)
    scratch = root / ".task-data" / "_scratch" / "tests"
    scratch.mkdir(parents=True)
    source = directory / "replay.sqlite3"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE sample (value TEXT)")
        db.execute("INSERT INTO sample VALUES ('synthetic')")
    (locks / f"{source.name}.writer.lock").touch()
    registry = json.dumps(
        {
            "version": 1,
            "read_databases": {"LOTTOLAB_REPLAY_BACKFILL_DB": source.name},
            "writable_databases": [source.name],
        }
    ).encode()
    (directory / "database-locations.json").write_bytes(registry)
    digest = hashlib.sha256(registry).hexdigest()
    row = {
        "time_utc": "2026-01-01T00:00:00Z",
        "task_id": "test",
        "operation": "test",
        "before_sha256": "0" * 64,
        "after_sha256": digest,
    }
    (directory / "REGISTRY_CHANGELOG.jsonl").write_text(json.dumps(row) + "\n")
    monkeypatch.setattr(guard, "_canonical_project_root", lambda: root)

    def copy_clone(src: Path, dst: Path) -> None:
        shutil.copyfile(src, dst)

    monkeypatch.setattr(guard, "_clonefile", copy_clone)
    return root, source, scratch


def args(output: Path, **kwargs: object) -> argparse.Namespace:
    values: dict[str, object] = {
        "out_dir": output,
        "base": None,
        "lottery": None,
        "window": None,
        "skip_structural": False,
    }
    values.update(kwargs)
    return argparse.Namespace(**values)


def writer(lock: Path) -> int:
    code = (
        "import fcntl,sys; f=open(sys.argv[1], 'rb');\n"
        "try: fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)\n"
        "except BlockingIOError: sys.exit(3)\nsys.exit(0)"
    )
    return subprocess.run([sys.executable, "-B", "-c", code, str(lock)], check=False).returncode


def test_unlocked_file_clone_lifetime_and_exit_code(
    setup_project: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, source, scratch = setup_project
    lock = root / "data/databases/locks" / f"{source.name}.writer.lock"
    captured: list[Path] = []

    def report(argv: object) -> int:
        passed = cast(list[str], argv)
        clone = Path(passed[passed.index("--db") + 1])
        captured.append(clone)
        assert clone.is_file() and clone != source
        assert writer(lock) == 0
        assert passed[passed.index("--lottery") + 1] == "BIG_LOTTO"
        assert passed[passed.index("--window") + 1] == "all"
        assert "--skip-structural" in passed
        return 7

    monkeypatch.setattr(cli.msa_acceptance_report, "main", report)
    result = cli.run(
        args(scratch / "out", lottery=["BIG_LOTTO"], window=["all"], skip_structural=True),
        root=root,
    )
    assert result == 7
    assert not captured[0].exists()


def test_writer_excluded_during_clone(
    setup_project: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, source, scratch = setup_project
    lock = root / "data/databases/locks" / f"{source.name}.writer.lock"

    def clone(src: Path, dst: Path) -> None:
        assert writer(lock) == 3
        shutil.copyfile(src, dst)

    monkeypatch.setattr(guard, "_clonefile", clone)

    def report(_argv: object) -> int:
        return 0

    monkeypatch.setattr(cli.msa_acceptance_report, "main", report)
    assert cli.run(args(scratch / "out"), root=root) == 0


def test_busy_lock_and_lease_refused(setup_project: tuple[Path, Path, Path]) -> None:
    root, source, scratch = setup_project
    lock = root / "data/databases/locks" / f"{source.name}.writer.lock"
    with lock.open("rb") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(PermissionError, match="lock is held"):
            cli.run(args(scratch / "busy"), root=root)
    lease = lock.with_name(f"{source.name}.lease.json")
    lease.write_text("pending")
    with pytest.raises(RuntimeError, match="lease exists"):
        cli.run(args(scratch / "lease"), root=root)


def test_replacement_during_clone_rejected(
    setup_project: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, source, scratch = setup_project
    lock = root / "data/databases/locks" / f"{source.name}.writer.lock"

    def clone(src: Path, dst: Path) -> None:
        shutil.copyfile(src, dst)
        lock.rename(lock.with_suffix(".old"))
        lock.touch()

    monkeypatch.setattr(guard, "_clonefile", clone)
    with pytest.raises(ValueError, match="lock identity changed"):
        cli.run(args(scratch / "out"), root=root)
    assert not list((scratch / "out").glob(".msa-apfs-clone-*"))


def test_report_exception_cleans_clone(
    setup_project: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, scratch = setup_project

    def report(argv: object) -> int:
        raise RuntimeError("report failed")

    monkeypatch.setattr(cli.msa_acceptance_report, "main", report)
    with pytest.raises(RuntimeError, match="report failed"):
        cli.run(args(scratch / "out"), root=root)
    assert not list((scratch / "out").glob(".msa-apfs-clone-*"))


def test_output_refuses_existing_and_symlink(setup_project: tuple[Path, Path, Path]) -> None:
    root, _, scratch = setup_project
    existing = scratch / "existing"
    existing.mkdir()
    (existing / "report.md").write_text("keep")
    with pytest.raises(FileExistsError):
        cli.run(args(existing), root=root)
    assert (existing / "report.md").read_text() == "keep"
    link = scratch / "link"
    link.symlink_to(existing, target_is_directory=True)
    with pytest.raises(ValueError, match="symlink"):
        cli.run(args(link / "new"), root=root)


@pytest.mark.parametrize("suffix", ["-wal", "-journal"])
def test_sidecar_refused(setup_project: tuple[Path, Path, Path], suffix: str) -> None:
    root, source, scratch = setup_project
    Path(str(source) + suffix).write_bytes(b"active")
    with pytest.raises(RuntimeError, match=r"sidecar|journal"):
        cli.run(args(scratch / "out"), root=root)


def test_source_symlink_refused(setup_project: tuple[Path, Path, Path]) -> None:
    root, source, scratch = setup_project
    replacement = source.with_name("other.sqlite3")
    source.rename(replacement)
    source.symlink_to(replacement)
    with pytest.raises(ValueError, match="symlink"):
        cli.run(args(scratch / "out"), root=root)


def test_source_replaced_during_clone(
    setup_project: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, scratch = setup_project

    def clone(src: Path, dst: Path) -> None:
        shutil.copyfile(src, dst)
        src.rename(src.with_suffix(".old"))
        shutil.copyfile(dst, src)

    monkeypatch.setattr(guard, "_clonefile", clone)
    with pytest.raises(ValueError, match="source changed"):
        cli.run(args(scratch / "out"), root=root)
    assert not list((scratch / "out").glob(".msa-apfs-clone-*"))


def test_lease_appearing_during_clone_stops_report(
    setup_project: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, source, scratch = setup_project
    lease = root / "data/databases/locks" / f"{source.name}.lease.json"

    def clone(src: Path, dst: Path) -> None:
        shutil.copyfile(src, dst)
        lease.touch()

    monkeypatch.setattr(guard, "_clonefile", clone)
    with pytest.raises(RuntimeError, match="lease exists"):
        cli.run(args(scratch / "out"), root=root)
    assert not list((scratch / "out").glob(".msa-apfs-clone-*"))


def test_missing_or_symlink_lock_refused(setup_project: tuple[Path, Path, Path]) -> None:
    root, source, scratch = setup_project
    lock = root / "data/databases/locks" / f"{source.name}.writer.lock"
    lock.unlink()
    with pytest.raises(FileNotFoundError):
        cli.run(args(scratch / "missing"), root=root)
    lock.symlink_to(source)
    with pytest.raises(ValueError, match="symlink"):
        cli.run(args(scratch / "symlink"), root=root)


def test_wrong_registry_or_nested_source_refused(setup_project: tuple[Path, Path, Path]) -> None:
    root, source, scratch = setup_project
    registry = source.parent / "database-locations.json"
    registry.write_text(
        '{"version":1,"read_databases":{"LOTTOLAB_REPLAY_BACKFILL_DB":"nested/replay.sqlite3"}}'
    )
    with pytest.raises(ValueError, match="registry verification"):
        cli.run(args(scratch / "out"), root=root)


def test_baseline_is_forwarded_without_asserting_comparison(
    setup_project: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, scratch = setup_project
    base = scratch / "base.json"
    base.write_text("{}")

    def report(argv: object) -> int:
        passed = cast(list[str], argv)
        assert passed[passed.index("--base") + 1] == str(base)
        return 1

    monkeypatch.setattr(cli.msa_acceptance_report, "main", report)
    assert cli.run(args(scratch / "out", base=base), root=root) == 1


def test_synthetic_apfs_smoke(
    setup_project: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    if sys.platform != "darwin":
        pytest.skip("macOS APFS clonefile is unavailable")
    root, _, scratch = setup_project
    # Load the genuine clonefile implementation, while keeping the fake project root.
    import importlib

    real_guard = importlib.reload(guard)
    monkeypatch.setattr(real_guard, "_canonical_project_root", lambda: root)
    monkeypatch.setattr(
        cli, "TemporaryApfsReadonlyScratchDbClone", real_guard.TemporaryApfsReadonlyScratchDbClone
    )

    from tools import msa_ranking_acceptance as acceptance

    from lottolab.infrastructure.persistence import project_database_paths, replay_backfill_store

    def synthetic_registry(_environment: object) -> dict[str, str]:
        return {}

    def synthetic_snapshot(
        store: object, _lotteries: object, _windows: object
    ) -> dict[str, object]:
        database = cast(replay_backfill_store.SQLiteBackfillStore, store).database
        with sqlite3.connect(f"{database.as_uri()}?mode=ro&immutable=1", uri=True) as db:
            assert db.execute("SELECT value FROM sample").fetchone() == ("synthetic",)
        return {"rankings": {}}

    monkeypatch.setattr(project_database_paths, "project_database_environment", synthetic_registry)
    monkeypatch.setattr(acceptance, "take_snapshot", synthetic_snapshot)
    try:
        assert cli.run(args(scratch / "smoke", skip_structural=True), root=root) == 0
    except real_guard.ApfsCloneUnavailableError as exc:
        pytest.skip(f"APFS clonefile unavailable on test filesystem: {exc}")
    assert not list((scratch / "smoke").glob(".msa-apfs-clone-*"))
    assert (scratch / "smoke" / "report.md").is_file()
    assert (scratch / "smoke" / "snapshot.json").is_file()


def test_space_failure_stops_before_report(
    setup_project: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, _, scratch = setup_project

    def no_space(_source: object, _dest: object, **_kwargs: object) -> guard.CloneHeadroom:
        raise guard.InsufficientScratchSpaceError(guard.CloneHeadroom(10, 0, 10))

    monkeypatch.setattr(guard, "assert_apfs_clone_headroom", no_space)
    with pytest.raises(guard.InsufficientScratchSpaceError, match="insufficient scratch space"):
        cli.run(args(scratch / "out"), root=root)
    assert not list((scratch / "out").glob(".msa-apfs-clone-*"))
