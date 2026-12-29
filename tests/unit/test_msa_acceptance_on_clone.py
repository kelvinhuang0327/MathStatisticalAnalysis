from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shlex
import shutil
import sqlite3
import stat
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any, cast

import pytest
from tools import msa_acceptance_on_clone as cli
from tools import msa_scratch_clone_guard as guard

from lottolab.infrastructure.persistence import (
    project_database_paths,
    replay_backfill_lineage,
    replay_backfill_store,
)

_NATIVE_CLONE = guard._clonefile  # pyright: ignore[reportPrivateUsage]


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
        "strict": False,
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
        assert "--strict" not in passed
        return 7

    monkeypatch.setattr(cli.msa_acceptance_report, "main", report)
    result = cli.run(
        args(scratch / "out", lottery=["BIG_LOTTO"], window=["all"], skip_structural=True),
        root=root,
    )
    assert result == 7
    assert not captured[0].exists()


def test_main_strict_requires_window_before_project_or_source_access(
    setup_project: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, _, scratch = setup_project
    out = scratch / "strict-without-window"

    def unexpected(*_: object, **__: object) -> Any:
        pytest.fail("strict validation must stop before project or source access")

    monkeypatch.setattr(cli, "canonical_project_root", unexpected)
    monkeypatch.setattr(cli, "run", unexpected)
    assert cli.main(["--out-dir", str(out), "--strict"]) == 2
    assert not out.exists()
    assert "NOT COMPARABLE: --strict requires an explicit --window" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("option", "value"), [("--lottery", "UNSUPPORTED"), ("--window", "UNSUPPORTED")]
)
def test_main_rejects_unsupported_report_choices_before_project_access(
    setup_project: tuple[Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    option: str,
    value: str,
) -> None:
    _, _, scratch = setup_project
    out = scratch / "unsupported-choice"

    def unexpected(*_: object, **__: object) -> Any:
        pytest.fail("argparse choices must reject unsupported report inputs")

    monkeypatch.setattr(cli, "canonical_project_root", unexpected)
    monkeypatch.setattr(cli, "run", unexpected)
    arguments = ["--out-dir", str(out), "--strict"]
    arguments.extend(["--lottery", "BIG_LOTTO"] if option == "--window" else ["--window", "FULL"])
    arguments.extend([option, value])
    with pytest.raises(SystemExit) as exc_info:
        cli.main(arguments)
    assert exc_info.value.code == 2
    assert not out.exists()


def test_main_strict_forwards_arguments_once_and_preserves_report_exit_code(
    setup_project: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    root, source, scratch = setup_project
    lock = root / "data/databases/locks" / f"{source.name}.writer.lock"
    base = scratch / "base.json"
    base.write_text("{}")
    monkeypatch.setattr(cli, "canonical_project_root", lambda: root)
    clone_calls: list[Path] = []

    def counted_clone(src: Path, dst: Path) -> None:
        clone_calls.append(dst)
        assert writer(lock) == 3
        shutil.copyfile(src, dst)

    monkeypatch.setattr(guard, "_clonefile", counted_clone)
    received: list[str] = []

    def report(argv: object) -> int:
        passed = cast(list[str], argv)
        received.extend(passed)
        clone = Path(passed[passed.index("--db") + 1])
        assert clone != source and clone.is_file()
        assert stat.S_IMODE(clone.stat().st_mode) & 0o222 == 0
        assert writer(lock) == 0
        assert passed.count("--strict") == 1
        assert passed[passed.index("--base") + 1] == str(base)
        assert passed[passed.index("--lottery") + 1] == "BIG_LOTTO"
        assert passed[passed.index("--window") + 1] == "FULL"
        assert "--skip-structural" in passed
        return 1

    monkeypatch.setattr(cli.msa_acceptance_report, "main", report)
    assert cli.main(
        [
            "--out-dir",
            str(scratch / "strict-forward"),
            "--base",
            str(base),
            "--lottery",
            "BIG_LOTTO",
            "--window",
            "FULL",
            "--skip-structural",
            "--strict",
        ]
    ) == 1
    assert received.count("--strict") == 1
    assert len(clone_calls) == 1
    assert not list((scratch / "strict-forward").glob(".msa-apfs-clone-*"))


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
        cli.run(args(scratch / "out", strict=True, window=["FULL"]), root=root)
    assert not list((scratch / "out").glob(".msa-apfs-clone-*"))


def _strict_row(number: int, *, ranked: bool) -> dict[str, Any]:
    return {
        "strategy_id": f"synthetic-{number}",
        "strategy_version": "v1",
        "execution_version": "e1",
        "dataset_identity": "d1",
        "run_id": "r1",
        "ticket_count": 3,
        "scope_status": "MANIFEST",
        "rank": number + 1 if ranked else None,
        "successes": 1,
        "evaluated": 2,
        "missing": 0,
        "rate": 0.5 if ranked else None,
        "baseline": 0.25,
        "delta": 0.25,
        "exact_expectation": 0.2,
        "structural_gain": -0.05,
        "predictive_gain": 0.3,
        "unknown_reason": None if ranked else "synthetic withholding",
    }


def test_wrapper_to_real_strict_report_compares_synthetic_rankings(
    setup_project: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    from lottolab.application import replay_official_ranking

    root, source, scratch = setup_project
    with sqlite3.connect(source) as database:
        database.execute("DROP TABLE sample")
        database.executescript(replay_backfill_store.SCHEMA_SQL)
        database.execute(
            "INSERT INTO replay_backfill_schema(version,checksum) VALUES(?,?)",
            (replay_backfill_store.SCHEMA_VERSION, replay_backfill_store.SCHEMA_CHECKSUM),
        )
        database.commit()
        database.execute("PRAGMA foreign_keys=ON")
        database.execute("BEGIN")
        replay_backfill_lineage.install_cell_lineage_schema(database)
        replay_backfill_lineage.install_execution_lineage_schema(database)
        database.commit()

    monkeypatch.setattr(cli, "canonical_project_root", lambda: root)

    def synthetic_registry(_environment: Mapping[str, str]) -> dict[str, str]:
        return {"LOTTOLAB_REPLAY_BACKFILL_DB": str(source)}

    monkeypatch.setattr(project_database_paths, "canonical_project_root", lambda: root)
    monkeypatch.setattr(project_database_paths, "project_database_environment", synthetic_registry)
    aggregate_mode = "ranked"

    def synthetic_aggregate(*_: Any, **__: Any) -> list[dict[str, Any]]:
        return [_strict_row(index, ranked=aggregate_mode == "ranked") for index in range(6)]

    monkeypatch.setattr(replay_official_ranking, "aggregate_ranking", synthetic_aggregate)
    clone_calls: list[Path] = []
    lock = root / "data/databases/locks" / f"{source.name}.writer.lock"

    def counted_clone(src: Path, dst: Path) -> None:
        clone_calls.append(dst)
        assert writer(lock) == 3
        shutil.copyfile(src, dst)

    monkeypatch.setattr(guard, "_clonefile", counted_clone)

    def run_report(name: str, *extra: str) -> int:
        return cli.main(
            [
                "--out-dir",
                str(scratch / name),
                "--lottery",
                "BIG_LOTTO",
                "--window",
                "FULL",
                "--skip-structural",
                "--strict",
                *extra,
            ]
        )

    seed_out = scratch / "seed"
    assert run_report("seed") == 2
    base = seed_out / "snapshot.json"
    assert base.is_file()
    seed_report = (seed_out / "report.md").read_text()
    assert "NOT COMPARABLE: strict comparison requires --base" in seed_report

    assert run_report("same", "--base", str(base)) == 0
    same_snapshot = json.loads((scratch / "same" / "snapshot.json").read_text())
    base_snapshot = json.loads(base.read_text())
    assert (
        same_snapshot["provenance"]["fingerprints"]
        == base_snapshot["provenance"]["fingerprints"]
    )
    assert "結論:比較通過" in (scratch / "same" / "report.md").read_text()

    aggregate_mode = "withheld"
    assert run_report("dropped", "--base", str(base)) == 1
    dropped_report = (scratch / "dropped" / "report.md").read_text()
    assert "valid ranks 6 -> 0" in dropped_report
    assert "結論:比較未通過" in dropped_report
    dropped_snapshot = json.loads((scratch / "dropped" / "snapshot.json").read_text())
    assert (
        dropped_snapshot["provenance"]["fingerprints"]
        == base_snapshot["provenance"]["fingerprints"]
    )

    mismatched = json.loads(base.read_text())
    mismatched["rankings"] = {"BIG_LOTTO/RECENT_50": mismatched["rankings"]["BIG_LOTTO/FULL"]}
    mismatched["provenance"]["fingerprints"] = {
        "BIG_LOTTO/RECENT_50": mismatched["provenance"]["fingerprints"]["BIG_LOTTO/FULL"]
    }
    mismatched_base = scratch / "mismatched-base.json"
    mismatched_base.write_text(json.dumps(mismatched))
    aggregate_mode = "ranked"
    assert run_report("incomparable", "--base", str(mismatched_base)) == 2
    incomparable_report = (scratch / "incomparable" / "report.md").read_text()
    assert "結論:無法比較" in incomparable_report
    assert "snapshots cover different rankings" in incomparable_report

    assert len(clone_calls) == 4
    for name in ("seed", "same", "dropped", "incomparable"):
        assert not list((scratch / name).glob(".msa-apfs-clone-*"))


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
    root, source, scratch = setup_project
    # Load the genuine clonefile implementation, while keeping the fake project root.
    import importlib

    real_guard = importlib.reload(guard)
    monkeypatch.setattr(real_guard, "_canonical_project_root", lambda: root)
    monkeypatch.setattr(project_database_paths, "canonical_project_root", lambda: root)
    monkeypatch.setattr(
        cli, "TemporaryApfsReadonlyScratchDbClone", real_guard.TemporaryApfsReadonlyScratchDbClone
    )

    from tools import msa_ranking_acceptance as acceptance

    def synthetic_registry(_environment: object) -> dict[str, str]:
        return {"LOTTOLAB_REPLAY_BACKFILL_DB": str(source)}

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


@pytest.fixture
def pre_import(
    setup_project: tuple[Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path, Path, Path]:
    _, source, scratch = setup_project
    lease = source.parent / "locks" / f"{source.name}.lease.json"
    lease.write_text(json.dumps({"mode": "WRITE", "creator_pid": os.getpid()}))
    backup = source.parent / "backups" / f"{source.name}.20261228T120000Z.abc.sqlite3"
    backup.parent.mkdir()
    shutil.copyfile(source, backup)
    log = source.parent / "MERGE_CHANGELOG.jsonl"
    log.write_text(
        json.dumps({"after_sha256": "0" * 64}) + "\n"
        + json.dumps({"target": str(source), "after_sha256": _digest(backup)}) + "\n"
    )
    with sqlite3.connect(source) as db:
        db.execute("UPDATE sample SET value='latest'")
    assert _digest(source) != _digest(backup)
    if sys.platform != "darwin":
        def no_writer(_: Path) -> None:
            pass

        monkeypatch.setattr(guard, "_require_closed_for_writes", no_writer)
    return source, scratch, lease, backup


def _digest(database: Path) -> str:
    return hashlib.sha256(database.read_bytes()).hexdigest()


def test_pre_import_clone_check_release(
    pre_import: tuple[Path, Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source, scratch, _, backup = pre_import
    if sys.platform == "darwin":
        monkeypatch.setattr(guard, "_clonefile", _NATIVE_CLONE)
    destination = scratch / "read only.db"
    options = ["--allow-pre-import-backup"]
    check = ["check", "--source", str(source), "--dest", str(scratch)]
    clone = ["clone", "--source", str(source), "--dest", str(destination), "--holder", "test"]
    for command, rc in ((check, 1), (clone, 2)):
        assert guard.main(command) == rc
        assert shlex.split(capsys.readouterr().err.splitlines()[-1])[3:] == command + options
        assert not list(scratch.iterdir())
    digest = _digest(backup)
    assert guard.main(check + options) == 0
    result = json.loads(capsys.readouterr().out)
    assert result["allowed"] and not result["modes"]["backup"]["allowed"]
    assert result["source_sha256"] == digest
    assert backup.name in result["pre_import_backup"]
    assert guard.main(clone + options) == 0
    report = json.loads(capsys.readouterr().out)
    holder = json.loads(Path(report["holder_path"]).read_text())
    assert holder == report["holder"]
    assert holder["source_path"] == str(backup)
    assert holder["source_sha256"] == digest
    assert "內容是匯入前的狀態" in holder["pre_import_backup"]
    assert backup.name in holder["pre_import_backup"] and digest in holder["pre_import_backup"]
    assert _digest(destination) == digest
    assert stat.S_IMODE(destination.stat().st_mode) == 0o444
    backup.unlink()
    with sqlite3.connect(f"{destination.as_uri()}?mode=ro&immutable=1", uri=True) as db:
        assert db.execute("SELECT value FROM sample").fetchone() == ("synthetic",)
        with pytest.raises(sqlite3.OperationalError):
            db.execute("DELETE FROM sample")
    db.close()

    def closed(paths: list[Path], _: Path) -> dict[Path, tuple[bool, None]]:
        return {item: (False, None) for item in paths}

    if sys.platform != "darwin":
        monkeypatch.setattr(guard, "lsof_status", closed)
    assert guard.main(["release", "--clone", str(destination), "--holder", "test"]) == 0
    assert not list(scratch.iterdir())


def test_pre_import_without_lease_uses_latest(
    pre_import: tuple[Path, Path, Path, Path],
) -> None:
    source, scratch, lease, backup = pre_import
    lease_object = guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch, allow_pre_import_backup=True
    )
    with lease_object as clone:
        assert _digest(clone) == _digest(backup)
    lease.unlink()
    with lease_object as clone:
        assert _digest(clone) == _digest(source)
        assert lease_object.backup is None
        assert "pre_import_backup" not in Path(f"{clone}.holder.json").read_text()
    assert not list(scratch.iterdir())


@pytest.mark.parametrize(
    "case",
    ["digest", "hash-error", "partial", "wal", "journal", "symlink", "directory-link",
     "replace", "late-wal", "lease-change", "log-change", "truncated-log", "invalid-digest",
     "dead-lease", "hardlink", "newer-mismatch"],
)
def test_pre_import_rejected_without_residue(
    pre_import: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    source, scratch, lease, backup = pre_import
    log = source.parent / "MERGE_CHANGELOG.jsonl"
    if case == "digest":
        log.write_text(log.read_text() + json.dumps({"after_sha256": "1" * 64}) + "\n")
    elif case == "hash-error":
        def fail_hash(_: Path) -> str:
            raise OSError("cannot hash")

        monkeypatch.setattr(guard, "_sha256_file", fail_hash)
    elif case == "partial":
        backup.write_bytes(backup.read_bytes()[:1024])
    elif case in {"wal", "journal"}:
        Path(f"{backup}-{case}").touch()
    elif case == "symlink":
        backup.symlink_to(backup.rename(backup.with_suffix(".other")))
    elif case == "directory-link":
        backup.parent.symlink_to(backup.parent.rename(backup.parent.with_name("elsewhere")))
    elif case == "hardlink":
        os.link(backup, backup.parent / "alias")
    elif case == "truncated-log":
        log.write_text(log.read_text() + "{")
    elif case == "invalid-digest":
        log.write_text('{"after_sha256":"?"}\n')
    elif case == "dead-lease":
        def dead(_: int) -> bool:
            return False

        monkeypatch.setattr(guard, "_pid_alive", dead)
    elif case == "newer-mismatch":
        shutil.copyfile(source, backup.with_name(backup.name.replace("120000", "130000")))

    def changing_clone(src: Path, dst: Path) -> None:
        shutil.copyfile(src, dst)
        if case == "late-wal":
            Path(f"{backup}-wal").touch()
        if case in {"replace", "lease-change", "log-change"}:
            item = {"replace": backup, "lease-change": lease, "log-change": log}[case]
            shutil.copyfile(item.rename(item.with_suffix(".old")), item)

    monkeypatch.setattr(guard, "_clonefile", changing_clone)
    with (
        pytest.raises((ValueError, OSError, RuntimeError)),
        guard.TemporaryApfsReadonlyScratchDbClone(source, scratch, allow_pre_import_backup=True),
    ):
        pytest.fail("unsafe backup accepted")
    assert not list(scratch.iterdir())
    assert not any(p.is_file() for p in scratch.parent.rglob("*"))


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS lsof writer detection")
def test_pre_import_open_writer_blocked(pre_import: tuple[Path, Path, Path, Path]) -> None:
    source, scratch, _, backup = pre_import
    with (
        backup.open("r+b"),
        pytest.raises(ValueError, match="open for writing"),
        guard.TemporaryApfsReadonlyScratchDbClone(source, scratch, allow_pre_import_backup=True),
    ):
        pytest.fail("writer must block even before its first write")
    assert not list(scratch.iterdir())


def test_pre_import_acceptance_while_locked(
    pre_import: tuple[Path, Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source, scratch, _, backup = pre_import
    root = source.parents[2]
    lock = source.parent / "locks" / f"{source.name}.writer.lock"
    out = scratch / "report output"
    monkeypatch.setattr(cli, "canonical_project_root", lambda: root)
    def registry(_: object) -> dict[str, str]:
        return {"LOTTOLAB_REPLAY_BACKFILL_DB": str(source)}

    monkeypatch.setattr(project_database_paths, "canonical_project_root", lambda: root)
    monkeypatch.setattr(project_database_paths, "project_database_environment", registry)

    def snapshot(store: Any, _lotteries: object, _windows: object) -> dict[str, object]:
        assert store.database != backup
        assert _digest(store.database) == _digest(backup)
        return {"rankings": {}}

    monkeypatch.setattr(cli.msa_ranking_acceptance, "take_snapshot", snapshot)
    command = ["--out-dir", str(out), "--skip-structural"]
    with guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch, allow_pre_import_backup=True
    ) as copy:
        with pytest.raises(SystemExit, match="clone source does not match"):
            cli.msa_acceptance_report.main(["--db", str(copy), *command])
        assert not out.exists()
    with lock.open("rb") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX | fcntl.LOCK_NB)
        assert cli.main(command) == 2
        assert not out.exists()
        retry = shlex.split(capsys.readouterr().err.splitlines()[-1])[3:]
        assert retry == [*command, "--allow-pre-import-backup"]
        assert cli.main(retry) == 0
    notice = json.loads((out / "snapshot.json").read_text())["pre_import_backup"]
    assert notice in (out / "report.md").read_text() and notice in capsys.readouterr().out
    assert "內容是匯入前的狀態" in notice and _digest(backup) in notice and backup.name in notice
    assert not list(out.glob(".msa-apfs-clone-*"))


def test_pre_import_cached_digest_still_requires_last_after_sha256(
    pre_import: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, scratch, _, backup = pre_import
    context = guard.TemporaryApfsReadonlyScratchDbClone(
        source, scratch, allow_pre_import_backup=True
    )
    with context as clone:
        assert _digest(clone) == _digest(backup)

    def unexpected_hash(_: Path) -> str:
        pytest.fail("unchanged verified source must be reused")

    def extents(_fd: int, size: int) -> list[tuple[int, int]]:
        return [(123, size)]

    monkeypatch.setattr(guard, "_sha256_file", unexpected_hash)
    monkeypatch.setattr(guard, "read_file_physical_extents", extents)
    check = ["check", "--source", str(source), "--dest", str(scratch), "--allow-pre-import-backup"]
    assert guard.main(check) == 0
    with context:
        assert context.verification_mode == "REUSED"
    log = source.parent / "MERGE_CHANGELOG.jsonl"
    log.write_text(log.read_text() + json.dumps({"after_sha256": "1" * 64}) + "\n")
    assert guard.main(check) == 2
    with pytest.raises(ValueError, match="after_sha256"), context:
        pytest.fail("a previous verification cannot override the last changelog entry")
    assert not list(scratch.iterdir())


def test_pre_import_change_at_publication_removes_only_own_files(
    pre_import: tuple[Path, Path, Path, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    source, scratch, _, backup = pre_import
    destination = scratch / "copy.db"
    original_link = os.link

    def replace_after_link(src: Path, dst: Path) -> None:
        original_link(src, dst)
        if dst == destination:
            shutil.copyfile(backup.rename(backup.with_suffix(".old")), backup)

    monkeypatch.setattr(os, "link", replace_after_link)
    assert guard.main([
        "clone", "--source", str(source), "--dest", str(destination),
        "--holder", "test", "--allow-pre-import-backup",
    ]) == 2
    assert not any(p.is_file() for p in scratch.parent.rglob("*"))
    assert backup.is_file()
