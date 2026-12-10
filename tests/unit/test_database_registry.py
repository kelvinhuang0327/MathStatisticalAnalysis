from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
from typer.testing import CliRunner

from lottolab.infrastructure.persistence import database_registry as registry
from lottolab.infrastructure.persistence import project_database_paths
from lottolab.interfaces.cli import database_registry as registry_cli
from lottolab.interfaces.cli.main import app as main_app

TASK_ID = "REGISTRY_TEST_TASK"
OTHER_TASK_ID = "OLD_REGISTRY_TASK"


@pytest.fixture(autouse=True)
def interactive_confirmation(monkeypatch: pytest.MonkeyPatch) -> None:
    """Give write tests a terminal unless they explicitly test its absence."""
    monkeypatch.setattr(registry, "_stdin_is_interactive", lambda: True)
    monkeypatch.setattr(registry, "_read_terminal_confirmation", _confirm_y)


def _confirm_y(_prompt: str) -> str:
    return "y"


def _confirm_n(_prompt: str) -> str:
    return "n"


def _confirm_from_stdin(prompt: str) -> str:
    return input(prompt)


def _reject_confirmation(_prompt: str) -> str:
    pytest.fail("confirmation must not be read from noninteractive stdin")


@pytest.fixture
def fake_project(tmp_path: Path) -> Path:
    root = tmp_path / "fake-canonical"
    directory = root / "data" / "databases"
    directory.mkdir(parents=True)
    _write_registry(directory / registry.REGISTRY_FILENAME)
    return root


def _write_registry(path: Path, *, writable: list[str] | None = None) -> bytes:
    payload = (
        json.dumps(
            {
                "version": 1,
                "read_databases": {"LOTTOLAB_TEST_DB": "test.sqlite3"},
                "writable_databases": writable if writable is not None else [],
            },
            indent=2,
        )
        + "\n"
    )
    raw = payload.encode("utf-8")
    path.write_bytes(raw)
    return raw


def _write_sqlite_database(path: Path, *, table_name: str = "draws") -> Path:
    connection = sqlite3.connect(path)
    try:
        connection.execute(f"CREATE TABLE {table_name} (draw_id INTEGER PRIMARY KEY)")
        connection.commit()
    finally:
        connection.close()
    return path


def _write_sqlite_database_with_tables(path: Path, table_names: tuple[str, ...]) -> Path:
    connection = sqlite3.connect(path)
    try:
        for table_name in table_names:
            connection.execute(f'CREATE TABLE "{table_name}" (draw_id INTEGER PRIMARY KEY)')
        connection.commit()
    finally:
        connection.close()
    return path


def _add_sqlite_table(path: Path, table_name: str) -> None:
    connection = sqlite3.connect(path)
    try:
        connection.execute(f'CREATE TABLE "{table_name}" (draw_id INTEGER PRIMARY KEY)')
        connection.commit()
    finally:
        connection.close()


def _prepare_cli_table_switch(
    fake_project: Path,
    tmp_path: Path,
    *,
    operation: str,
    new_tables: tuple[str, ...],
) -> tuple[Path, Path]:
    old_database, _source_database = _prepare_read_database_pair(fake_project, tmp_path)
    _add_sqlite_table(old_database, "metadata")
    if operation == "install-read":
        candidate_path = tmp_path / "candidate.sqlite3"
    else:
        candidate_path = registry.database_directory(fake_project) / "candidate.sqlite3"
    return old_database, _write_sqlite_database_with_tables(candidate_path, new_tables)


def _prepare_read_database_pair(fake_project: Path, tmp_path: Path) -> tuple[Path, Path]:
    database_directory = registry.database_directory(fake_project)
    old_database = _write_sqlite_database(database_directory / "test.sqlite3")
    current_hash = _registry_hash(fake_project)
    _write_log(fake_project, [_row("0" * 64, current_hash)])
    source_database = _write_sqlite_database(tmp_path / "source.sqlite3")
    connection = sqlite3.connect(source_database)
    try:
        connection.execute("INSERT INTO draws (draw_id) VALUES (1)")
        connection.commit()
    finally:
        connection.close()
    return old_database, source_database


def _registry_hash(project: Path) -> str:
    return hashlib.sha256(registry.registry_path(project).read_bytes()).hexdigest()


def _row(before_hash: str, after_hash: str, *, task_id: str = OTHER_TASK_ID) -> dict[str, object]:
    return {
        "time_utc": "2026-11-06T00:00:00Z",
        "task_id": task_id,
        "file": registry.REGISTRY_FILENAME,
        "operation": "backfill",
        "before_sha256": before_hash,
        "after_sha256": after_hash,
        "authorization_path": "/tmp/authorization.txt",
        "tool": None,
        "status": "RECORDED",
        "evidence": [],
        "note": "",
    }


def _write_log(project: Path, rows: list[dict[str, object]]) -> None:
    path = registry.changelog_path(project)
    path.write_text(
        "".join(json.dumps(row, separators=(",", ":")) + "\n" for row in rows),
        encoding="utf-8",
    )


def _authorization(tmp_path: Path, task_id: str = TASK_ID) -> Path:
    path = tmp_path / "authorization.txt"
    path.write_text(f"我授權 {task_id}\n", encoding="utf-8")
    return path


def _valid_backfill_entry(current_hash: str) -> dict[str, object]:
    return {
        "time": "2026-11-04T09:30:00Z",
        "task_id": "HISTORICAL_TASK",
        "before_sha256": "0" * 64,
        "after_sha256": current_hash,
        "evidence": ["evidence/old-change.txt"],
        "status": "RECORDED",
    }


def test_verify_no_changelog_is_read_only_and_creates_no_files(
    fake_project: Path, interactive_confirmation: None
) -> None:
    directory = registry.database_directory(fake_project)
    before = sorted(path.relative_to(fake_project).as_posix() for path in fake_project.rglob("*"))

    result = registry.verify_registry(fake_project)

    after = sorted(path.relative_to(fake_project).as_posix() for path in fake_project.rglob("*"))
    assert result.status == "NO_CHANGELOG"
    assert result.registry_sha256 == _registry_hash(fake_project)
    assert result.changelog_after_sha256 is None
    assert result.task_id is None
    assert before == after
    assert not (directory / "locks").exists()


def test_verify_ok_reports_registry_and_last_changelog_hash(fake_project: Path) -> None:
    current_hash = _registry_hash(fake_project)
    legacy_row = _row("0" * 64, current_hash)
    _write_log(fake_project, [legacy_row])

    result = registry.verify_registry(fake_project)

    assert "confirmation" not in legacy_row
    assert result.status == "OK"
    assert result.registry_sha256 == current_hash
    assert result.changelog_after_sha256 == current_hash
    assert result.task_id == OTHER_TASK_ID
    assert not (registry.database_directory(fake_project) / "locks").exists()


def test_verify_unrecorded_change_reports_both_hashes(fake_project: Path) -> None:
    _write_log(fake_project, [_row("0" * 64, "1" * 64)])

    result = registry.verify_registry(fake_project)

    assert result.status == "UNRECORDED_CHANGE"
    assert result.registry_sha256 == _registry_hash(fake_project)
    assert result.changelog_after_sha256 == "1" * 64
    assert result.task_id == OTHER_TASK_ID


@pytest.mark.parametrize("malformed", [False, True], ids=["disconnected-chain", "invalid-json"])
def test_verify_broken_chain(malformed: bool, fake_project: Path) -> None:
    current_hash = _registry_hash(fake_project)
    first = _row("0" * 64, "1" * 64)
    if malformed:
        registry.changelog_path(fake_project).write_text(
            json.dumps(first) + "\nnot-json\n", encoding="utf-8"
        )
    else:
        second = _row("2" * 64, current_hash, task_id="SECOND_TASK")
        _write_log(fake_project, [first, second])

    result = registry.verify_registry(fake_project)

    assert result.status == "BROKEN_CHAIN"
    assert result.exit_code == registry.VERIFY_EXIT_CODES["BROKEN_CHAIN"]
    assert not (registry.database_directory(fake_project) / "locks").exists()


def test_verify_empty_changelog_is_no_changelog(fake_project: Path) -> None:
    registry.changelog_path(fake_project).write_bytes(b"")

    result = registry.verify_registry(fake_project)

    assert result.status == "NO_CHANGELOG"


def test_add_refuses_unverified_registry_and_releases_lease(fake_project: Path) -> None:
    with pytest.raises(registry.RegistryError, match="run backfill"):
        registry.add_writable(
            fake_project,
            "new.sqlite3",
            task_id=TASK_ID,
        )

    lease = registry.database_directory(fake_project) / "locks" / registry.LEASE_FILENAME
    assert not lease.exists()
    assert registry.verify_registry(fake_project).status == "NO_CHANGELOG"


def test_lease_content_and_release(
    fake_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _registry_hash(fake_project)
    _write_log(fake_project, [_row("0" * 64, before)])
    verify = registry.verify_registry
    observed: dict[str, object] = {}

    def observe_lease(project_root: Path) -> registry.VerificationResult:
        lease = registry.database_directory(project_root) / "locks" / registry.LEASE_FILENAME
        payload = json.loads(lease.read_text(encoding="utf-8"))
        observed.update(cast(dict[str, object], payload))
        return verify(project_root)

    monkeypatch.setattr(registry, "verify_registry", observe_lease)
    registry.add_writable(fake_project, "new.sqlite3", task_id=TASK_ID)

    assert observed["task_id"] == TASK_ID
    assert observed["mode"] == "WRITE"
    assert observed["authorization_path"] is None
    assert isinstance(observed["started_at"], str)
    assert isinstance(observed["expected_end_at"], str)
    assert not (
        registry.database_directory(fake_project) / "locks" / registry.LEASE_FILENAME
    ).exists()


def test_lease_conflict_reports_other_process_content_without_removing_lease(
    fake_project: Path
) -> None:
    current_hash = _registry_hash(fake_project)
    _write_log(fake_project, [_row("0" * 64, current_hash)])
    locks = registry.database_directory(fake_project) / "locks"
    locks.mkdir()
    lease = locks / registry.LEASE_FILENAME
    other_content = json.dumps({"task_id": "OTHER", "mode": "WRITE"}) + "\n"
    child_code = (
        "import sys\n"
        "from pathlib import Path\n"
        "path=Path(sys.argv[1])\n"
        "with path.open('x', encoding='utf-8') as handle:\n"
        f"    handle.write({other_content!r})\n"
        "    handle.flush()\n"
        "print('READY', flush=True)\n"
        "sys.stdin.readline()\n"
    )
    process = subprocess.Popen(
        (sys.executable, "-B", "-c", child_code, str(lease)),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        assert process.stdout is not None
        ready = process.stdout.readline().strip()
        if ready != "READY":
            assert process.stderr is not None
            raise AssertionError(f"lease holder did not start: {process.stderr.read()}")
        with pytest.raises(registry.RegistryError) as error:
            registry.add_writable(
                fake_project,
                "new.sqlite3",
                task_id=TASK_ID,
            )

        assert error.value.status == "WAITING_ON_LEASE"
        assert error.value.exit_code == 75
        assert "WAITING_ON_LEASE" in str(error.value)
        assert other_content.strip() in str(error.value)
        assert lease.read_text(encoding="utf-8") == other_content
    finally:
        if process.poll() is None and process.stdin is not None:
            process.stdin.write("release\n")
            process.stdin.flush()
            process.stdin.close()
        process.wait(timeout=10)


def test_write_rejects_symlinked_locks_directory(fake_project: Path, tmp_path: Path) -> None:
    current_hash = _registry_hash(fake_project)
    _write_log(fake_project, [_row("0" * 64, current_hash)])
    directory = registry.database_directory(fake_project)
    outside = tmp_path / "outside-locks"
    outside.mkdir()
    (directory / "locks").symlink_to(outside, target_is_directory=True)

    with pytest.raises(registry.RegistryError, match="must not be a symlink"):
        registry.add_writable(
            fake_project,
            "new.sqlite3",
            task_id=TASK_ID,
        )

    assert list(outside.iterdir()) == []


def test_add_remove_preserve_other_fields_and_record_changelog(
    fake_project: Path
) -> None:
    registry_file = registry.registry_path(fake_project)
    _write_registry(registry_file, writable=["existing.sqlite3"])
    initial_hash = _registry_hash(fake_project)
    _write_log(fake_project, [_row("0" * 64, initial_hash)])
    added = registry.add_writable(fake_project, "new.sqlite3", task_id=TASK_ID)
    after_add = registry_file.read_text(encoding="utf-8")
    parsed_after_add = json.loads(after_add)
    assert parsed_after_add["version"] == 1
    assert parsed_after_add["read_databases"] == {"LOTTOLAB_TEST_DB": "test.sqlite3"}
    assert parsed_after_add["writable_databases"] == ["existing.sqlite3", "new.sqlite3"]
    assert '\n  "read_databases"' in after_add
    assert added.before_sha256 == initial_hash
    assert registry.verify_registry(fake_project).status == "OK"

    removed = registry.remove_writable(fake_project, "existing.sqlite3", task_id=TASK_ID)
    parsed_after_remove = json.loads(registry_file.read_text(encoding="utf-8"))
    assert parsed_after_remove["writable_databases"] == ["new.sqlite3"]
    assert removed.before_sha256 == added.after_sha256
    assert registry.verify_registry(fake_project).status == "OK"

    with pytest.raises(registry.RegistryError, match="already writable"):
        registry.add_writable(fake_project, "new.sqlite3", task_id=TASK_ID)
    with pytest.raises(registry.RegistryError, match="not writable"):
        registry.remove_writable(
            fake_project, "missing.sqlite3", task_id=TASK_ID
        )

    rows = [
        cast(dict[str, object], json.loads(line))
        for line in registry.changelog_path(fake_project).read_text(encoding="utf-8").splitlines()
    ]
    add_row = rows[-2]
    remove_row = rows[-1]
    required = {
        "time_utc",
        "task_id",
        "file",
        "operation",
        "before_sha256",
        "after_sha256",
        "authorization_path",
        "tool",
        "status",
        "evidence",
        "note",
    }
    assert required <= add_row.keys()
    assert required <= remove_row.keys()
    assert add_row["operation"] == "add"
    assert remove_row["operation"] == "remove"
    assert add_row["status"] == remove_row["status"] == "RECORDED"
    assert add_row["authorization_path"] is None
    assert add_row["confirmation"] == {
        "time_utc": add_row["time_utc"],
        "method": "interactive_terminal_y",
    }
    assert remove_row["confirmation"] == {
        "time_utc": remove_row["time_utc"],
        "method": "interactive_terminal_y",
    }
    assert add_row["evidence"] == []
    assert isinstance(add_row["time_utc"], str)


@pytest.mark.parametrize(
    ("operation", "initial_writable", "database_filename"),
    [
        ("add", [], "new.sqlite3"),
        ("remove", ["existing.sqlite3"], "existing.sqlite3"),
    ],
)
def test_terminal_y_confirms_add_and_remove_and_keeps_registry_verified(
    operation: str,
    initial_writable: list[str],
    database_filename: str,
    fake_project: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    registry_file = registry.registry_path(fake_project)
    _write_registry(registry_file, writable=initial_writable)
    before_hash = _registry_hash(fake_project)
    _write_log(fake_project, [_row("0" * 64, before_hash)])

    result = getattr(registry, f"{operation}_writable")(
        fake_project, database_filename, task_id="draw writer note"
    )

    expected = [database_filename] if operation == "add" else []
    parsed = json.loads(registry_file.read_text(encoding="utf-8"))
    assert parsed["writable_databases"] == expected
    assert result.operation == operation
    assert registry.verify_registry(fake_project).status == "OK"
    row = cast(
        dict[str, object],
        json.loads(registry.changelog_path(fake_project).read_text(encoding="utf-8").splitlines()[-1]),
    )
    assert row["task_id"] == "draw writer note"
    assert row["confirmation"] == {
        "time_utc": row["time_utc"],
        "method": "interactive_terminal_y",
    }
    output = capsys.readouterr().out
    assert f"Registry file: {registry_file}" in output
    assert f"Database to {operation}: {database_filename}" in output
    assert "writable_databases before:" in output
    assert "writable_databases after:" in output


@pytest.mark.parametrize(
    ("operation", "initial_writable", "database_filename"),
    [
        ("add", [], "new.sqlite3"),
        ("remove", ["existing.sqlite3"], "existing.sqlite3"),
    ],
)
def test_non_y_confirmation_leaves_registry_and_changelog_bytes_unchanged(
    operation: str,
    initial_writable: list[str],
    database_filename: str,
    fake_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry_file = registry.registry_path(fake_project)
    _write_registry(registry_file, writable=initial_writable)
    _write_log(fake_project, [_row("0" * 64, _registry_hash(fake_project))])
    before_registry = registry_file.read_bytes()
    before_changelog = registry.changelog_path(fake_project).read_bytes()
    monkeypatch.setattr(registry, "_read_terminal_confirmation", _confirm_n)

    with pytest.raises(registry.RegistryError, match="not exactly 'y'"):
        getattr(registry, f"{operation}_writable")(fake_project, database_filename)

    assert registry_file.read_bytes() == before_registry
    assert registry.changelog_path(fake_project).read_bytes() == before_changelog
    lease = registry.database_directory(fake_project) / "locks" / registry.LEASE_FILENAME
    assert not lease.exists()


@pytest.mark.parametrize(
    ("operation", "initial_writable", "database_filename"),
    [
        ("add", [], "new.sqlite3"),
        ("remove", ["existing.sqlite3"], "existing.sqlite3"),
    ],
)
def test_noninteractive_stdin_rejects_add_and_remove_without_writes(
    operation: str,
    initial_writable: list[str],
    database_filename: str,
    fake_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry_file = registry.registry_path(fake_project)
    _write_registry(registry_file, writable=initial_writable)
    _write_log(fake_project, [_row("0" * 64, _registry_hash(fake_project))])
    before_registry = registry_file.read_bytes()
    before_changelog = registry.changelog_path(fake_project).read_bytes()
    monkeypatch.setattr(registry, "_stdin_is_interactive", lambda: False)
    monkeypatch.setattr(
        registry,
        "_read_terminal_confirmation",
        _reject_confirmation,
    )

    with pytest.raises(registry.RegistryError, match="stdin is not a TTY") as error:
        getattr(registry, f"{operation}_writable")(fake_project, database_filename)

    assert error.value.status == "INTERACTIVE_TERMINAL_REQUIRED"
    assert registry_file.read_bytes() == before_registry
    assert registry.changelog_path(fake_project).read_bytes() == before_changelog
    lease = registry.database_directory(fake_project) / "locks" / registry.LEASE_FILENAME
    assert not lease.exists()


def test_install_read_y_copies_switches_and_records_verified_change(
    fake_project: Path, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    registry_file = registry.registry_path(fake_project)
    before_registry = registry_file.read_bytes()
    result = registry.install_read(
        fake_project,
        "LOTTOLAB_TEST_DB",
        source_database,
        task_id=TASK_ID,
    )

    parsed = json.loads(registry_file.read_text(encoding="utf-8"))
    new_filename = parsed["read_databases"]["LOTTOLAB_TEST_DB"]
    installed = registry.database_directory(fake_project) / new_filename
    assert new_filename != old_database.name
    assert installed.is_file()
    assert hashlib.sha256(installed.read_bytes()).hexdigest() == hashlib.sha256(
        source_database.read_bytes()
    ).hexdigest()
    assert old_database.is_file()
    assert parsed["read_databases"] == {"LOTTOLAB_TEST_DB": new_filename}
    assert result.operation == "install-read"
    assert result.before_sha256 == hashlib.sha256(before_registry).hexdigest()
    assert registry.verify_registry(fake_project).status == "OK"

    row = cast(
        dict[str, object],
        json.loads(registry.changelog_path(fake_project).read_text(encoding="utf-8").splitlines()[-1]),
    )
    assert row["operation"] == "install-read"
    assert row["key"] == "LOTTOLAB_TEST_DB"
    assert row["old_database_filename"] == old_database.name
    assert row["new_database_filename"] == new_filename
    assert row["old_database_sha256"] == hashlib.sha256(old_database.read_bytes()).hexdigest()
    assert row["new_database_sha256"] == hashlib.sha256(source_database.read_bytes()).hexdigest()
    assert row["confirmation"] == {
        "time_utc": row["time_utc"],
        "method": "interactive_terminal_y",
    }
    output = capsys.readouterr().out
    assert "read_databases KEY: LOTTOLAB_TEST_DB" in output
    assert f"old filename: {old_database.name}" in output
    assert f"new filename: {new_filename}" in output
    assert "old size_bytes:" in output and "new size_bytes:" in output
    assert "old sha256:" in output and "new sha256:" in output


def test_install_read_same_content_is_noop_without_confirmation(
    fake_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    registry.install_read(fake_project, "LOTTOLAB_TEST_DB", source_database)

    registry_file = registry.registry_path(fake_project)
    changelog_file = registry.changelog_path(fake_project)
    directory = registry.database_directory(fake_project)
    current_filename = json.loads(registry_file.read_text(encoding="utf-8"))["read_databases"][
        "LOTTOLAB_TEST_DB"
    ]
    before_registry = registry_file.read_bytes()
    before_changelog = changelog_file.read_bytes()
    before_filenames = {path.name for path in directory.iterdir()}
    source_sha256 = hashlib.sha256(source_database.read_bytes()).hexdigest()

    def fail_confirmation(_prompt: str) -> str:
        pytest.fail("confirmation must not be requested for identical database content")

    monkeypatch.setattr(registry, "_read_terminal_confirmation", fail_confirmation)
    with pytest.raises(registry.RegistryError) as error:
        registry.install_read(fake_project, "LOTTOLAB_TEST_DB", source_database)

    assert error.value.status == "ALREADY_INSTALLED"
    assert error.value.exit_code == 0
    assert "LOTTOLAB_TEST_DB" in str(error.value)
    assert current_filename in str(error.value)
    assert source_sha256 in str(error.value)
    assert "no changes were made" in str(error.value)
    assert current_filename != old_database.name
    assert registry_file.read_bytes() == before_registry
    assert changelog_file.read_bytes() == before_changelog
    assert {path.name for path in directory.iterdir()} == before_filenames


def test_install_read_non_y_leaves_all_files_unchanged(
    fake_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    directory = registry.database_directory(fake_project)
    before_registry = registry.registry_path(fake_project).read_bytes()
    before_changelog = registry.changelog_path(fake_project).read_bytes()
    before_names = {path.name for path in directory.iterdir()}
    monkeypatch.setattr(registry, "_read_terminal_confirmation", _confirm_n)

    with pytest.raises(registry.RegistryError, match="not exactly 'y'"):
        registry.install_read(fake_project, "LOTTOLAB_TEST_DB", source_database)

    assert registry.registry_path(fake_project).read_bytes() == before_registry
    assert registry.changelog_path(fake_project).read_bytes() == before_changelog
    assert {path.name for path in directory.iterdir()} == before_names


def test_add_read_cli_copies_new_key_and_records_add_read(
    fake_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    key = "LOTTOLAB_NEW_READ_DB"
    monkeypatch.setattr(registry_cli, "canonical_project_root", lambda: fake_project)
    monkeypatch.setattr(project_database_paths, "PROJECT_ROOT", fake_project)

    result = CliRunner().invoke(
        main_app,
        ["db-registry", "add-read", key, str(source_database), "--task-id", TASK_ID],
        input="y\n",
    )

    assert result.exit_code == 0, result.output
    parsed = json.loads(registry.registry_path(fake_project).read_text(encoding="utf-8"))
    new_filename = parsed["read_databases"][key]
    installed = registry.database_directory(fake_project) / new_filename
    assert installed.is_file()
    assert hashlib.sha256(installed.read_bytes()).digest() == hashlib.sha256(
        source_database.read_bytes()
    ).digest()
    assert parsed["read_databases"]["LOTTOLAB_TEST_DB"] == "test.sqlite3"
    assert registry.verify_registry(fake_project).status == "OK"

    row = json.loads(
        registry.changelog_path(fake_project).read_text(encoding="utf-8").splitlines()[-1]
    )
    assert row["operation"] == "add-read"
    assert row["task_id"] == TASK_ID
    assert row["key"] == key
    assert row["old_database_filename"] is None
    assert row["new_database_filename"] == new_filename
    assert row["new_database_sha256"] == hashlib.sha256(source_database.read_bytes()).hexdigest()
    assert "status=RECORDED operation=add-read" in result.output
    assert "before_sha256=" in result.output and "after_sha256=" in result.output
    assert f"task_id={TASK_ID}" in result.output
    assert f"read_databases KEY: {key}" in result.output
    assert f"source path: {source_database}" in result.output
    assert f"target filename: {new_filename}" in result.output
    assert f"new size_bytes: {source_database.stat().st_size}" in result.output
    assert "new sha256:" in result.output
    assert "tables: draws" in result.output


def test_add_read_rejects_existing_key_without_copy_or_write(
    fake_project: Path, tmp_path: Path
) -> None:
    _old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    registry_file = registry.registry_path(fake_project)
    changelog = registry.changelog_path(fake_project)
    before_registry = registry_file.read_bytes()
    before_changelog = changelog.read_bytes()
    directory = registry.database_directory(fake_project)
    before_names = {path.name for path in directory.iterdir()}

    with pytest.raises(
        registry.RegistryError, match=r"already exists.*install-read"
    ) as error:
        registry.add_read(fake_project, "LOTTOLAB_TEST_DB", source_database)

    assert error.value.status == "READ_KEY_EXISTS"
    assert registry_file.read_bytes() == before_registry
    assert changelog.read_bytes() == before_changelog
    assert {path.name for path in directory.iterdir()} == before_names


@pytest.mark.parametrize("key", ["FOO", "LOTTOLAB_x_DB"])
def test_add_read_rejects_invalid_key_format(
    key: str, fake_project: Path, tmp_path: Path
) -> None:
    _old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    registry_file = registry.registry_path(fake_project)
    before_registry = registry_file.read_bytes()
    directory = registry.database_directory(fake_project)
    before_names = {path.name for path in directory.iterdir()}

    with pytest.raises(registry.RegistryError, match="read database key") as error:
        registry.add_read(fake_project, key, source_database)

    assert error.value.status == "INVALID_READ_KEY"
    assert registry_file.read_bytes() == before_registry
    assert {path.name for path in directory.iterdir()} == before_names


def test_add_read_non_y_leaves_registry_and_database_directory_unchanged(
    fake_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    registry_file = registry.registry_path(fake_project)
    changelog = registry.changelog_path(fake_project)
    directory = registry.database_directory(fake_project)
    before_registry = registry_file.read_bytes()
    before_changelog = changelog.read_bytes()
    before_names = {path.name for path in directory.iterdir()}
    monkeypatch.setattr(registry, "_read_terminal_confirmation", _confirm_n)

    with pytest.raises(registry.RegistryError, match="not exactly 'y'"):
        registry.add_read(fake_project, "LOTTOLAB_NEW_READ_DB", source_database)

    assert registry_file.read_bytes() == before_registry
    assert changelog.read_bytes() == before_changelog
    assert {path.name for path in directory.iterdir()} == before_names


@pytest.mark.parametrize(
    "source_bytes",
    [b"not a SQLite database", b"SQLite format 3\x00" + b"x" * 80],
)
def test_add_read_rejects_invalid_or_quick_check_failing_source(
    source_bytes: bytes, fake_project: Path, tmp_path: Path
) -> None:
    _old_database, _valid_source = _prepare_read_database_pair(fake_project, tmp_path)
    invalid_source = tmp_path / "invalid.sqlite3"
    invalid_source.write_bytes(source_bytes)
    registry_file = registry.registry_path(fake_project)
    changelog = registry.changelog_path(fake_project)
    before_registry = registry_file.read_bytes()
    before_changelog = changelog.read_bytes()
    directory = registry.database_directory(fake_project)
    before_names = {path.name for path in directory.iterdir()}

    with pytest.raises(registry.RegistryError, match="quick_check failed") as error:
        registry.add_read(fake_project, "LOTTOLAB_NEW_READ_DB", invalid_source)

    assert error.value.status == "DATABASE_QUICK_CHECK_FAILED"
    assert registry_file.read_bytes() == before_registry
    assert changelog.read_bytes() == before_changelog
    assert {path.name for path in directory.iterdir()} == before_names


def test_add_read_exposes_registered_path_to_project_database_environment(
    fake_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    monkeypatch.setattr(project_database_paths, "PROJECT_ROOT", fake_project)
    registry.add_read(fake_project, "LOTTOLAB_NEW_READ_DB", source_database)

    environment = project_database_paths.project_database_environment({})
    registered_filename = json.loads(
        registry.registry_path(fake_project).read_text(encoding="utf-8")
    )["read_databases"]["LOTTOLAB_NEW_READ_DB"]

    assert environment["LOTTOLAB_NEW_READ_DB"] == str(
        registry.database_directory(fake_project) / registered_filename
    )


def test_add_read_changelog_failure_rolls_back_registry_and_copy(
    fake_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    registry_file = registry.registry_path(fake_project)
    changelog = registry.changelog_path(fake_project)
    directory = registry.database_directory(fake_project)
    before_registry = registry_file.read_bytes()
    before_changelog = changelog.read_bytes()
    before_names = {path.name for path in directory.iterdir()}

    def fail_changelog_append(
        _path: Path, _rows: tuple[dict[str, object], ...]
    ) -> None:
        raise registry.RegistryError("simulated changelog append failure")

    monkeypatch.setattr(registry, "_append_changelog", fail_changelog_append)
    with pytest.raises(registry.RegistryError, match="simulated changelog append failure"):
        registry.add_read(fake_project, "LOTTOLAB_NEW_READ_DB", source_database)

    assert registry_file.read_bytes() == before_registry
    assert changelog.read_bytes() == before_changelog
    assert {path.name for path in directory.iterdir() if path.name != "locks"} == before_names
    assert registry.verify_registry(fake_project).status == "OK"


def test_install_read_noninteractive_rejects_without_writes(
    fake_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    before_registry = registry.registry_path(fake_project).read_bytes()
    before_changelog = registry.changelog_path(fake_project).read_bytes()
    monkeypatch.setattr(registry, "_stdin_is_interactive", lambda: False)
    monkeypatch.setattr(registry, "_read_terminal_confirmation", _reject_confirmation)

    with pytest.raises(registry.RegistryError, match="stdin is not a TTY") as error:
        registry.install_read(fake_project, "LOTTOLAB_TEST_DB", source_database)

    assert error.value.status == "INTERACTIVE_TERMINAL_REQUIRED"
    assert registry.registry_path(fake_project).read_bytes() == before_registry
    assert registry.changelog_path(fake_project).read_bytes() == before_changelog
    assert {path.name for path in registry.database_directory(fake_project).iterdir()} == {
        "test.sqlite3",
        registry.REGISTRY_FILENAME,
        registry.CHANGELOG_FILENAME,
    }


def test_install_read_same_content_is_noop_with_noninteractive_stdin(
    fake_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    registry.install_read(fake_project, "LOTTOLAB_TEST_DB", source_database)
    registry_file = registry.registry_path(fake_project)
    changelog_file = registry.changelog_path(fake_project)
    directory = registry.database_directory(fake_project)
    current_filename = json.loads(registry_file.read_text(encoding="utf-8"))["read_databases"][
        "LOTTOLAB_TEST_DB"
    ]
    before_registry = registry_file.read_bytes()
    before_changelog = changelog_file.read_bytes()
    before_filenames = {path.name for path in directory.iterdir()}
    monkeypatch.setattr(registry, "_stdin_is_interactive", lambda: False)
    monkeypatch.setattr(registry, "_read_terminal_confirmation", _reject_confirmation)
    monkeypatch.setattr(registry_cli, "canonical_project_root", lambda: fake_project)
    monkeypatch.setattr(project_database_paths, "PROJECT_ROOT", fake_project)

    result = CliRunner().invoke(
        main_app,
        ["db-registry", "install-read", "LOTTOLAB_TEST_DB", str(source_database)],
        input="",
    )

    assert result.exit_code == 0, result.output
    assert "ALREADY_INSTALLED" in result.output
    assert current_filename in result.output
    assert registry_file.read_bytes() == before_registry
    assert changelog_file.read_bytes() == before_changelog
    assert {path.name for path in directory.iterdir()} == before_filenames


def test_install_read_rejects_unknown_key_and_symlink_source(
    fake_project: Path,
    tmp_path: Path,
) -> None:
    old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    with pytest.raises(registry.RegistryError, match="unknown read_databases key"):
        registry.install_read(fake_project, "LOTTOLAB_UNKNOWN", source_database)

    source_link = tmp_path / "source-link.sqlite3"
    source_link.symlink_to(source_database)
    with pytest.raises(registry.RegistryError, match="must not be a symlink"):
        registry.install_read(fake_project, "LOTTOLAB_TEST_DB", source_link)
    assert old_database.is_file()


def test_install_read_rejects_source_inside_database_directory(
    fake_project: Path, tmp_path: Path
) -> None:
    _old_database, _source_database = _prepare_read_database_pair(fake_project, tmp_path)
    existing = _write_sqlite_database(
        registry.database_directory(fake_project) / "candidate.sqlite3"
    )

    with pytest.raises(registry.RegistryError, match="outside data/databases"):
        registry.install_read(fake_project, "LOTTOLAB_TEST_DB", existing)


def test_install_read_rejects_table_set_mismatch(fake_project: Path, tmp_path: Path) -> None:
    _old_database, _source_database = _prepare_read_database_pair(fake_project, tmp_path)
    mismatched = _write_sqlite_database(tmp_path / "different.sqlite3", table_name="other")

    with pytest.raises(registry.RegistryError, match="table set does not match") as error:
        registry.install_read(fake_project, "LOTTOLAB_TEST_DB", mismatched)

    assert error.value.status == "DATABASE_TABLES_MISMATCH"


@pytest.mark.parametrize("operation", ["install-read", "set-read"])
def test_read_switch_allows_added_tables_and_records_them(
    operation: str,
    fake_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_database, candidate = _prepare_cli_table_switch(
        fake_project,
        tmp_path,
        operation=operation,
        new_tables=("draws", "metadata", "extension_lineage"),
    )
    monkeypatch.setattr(registry_cli, "canonical_project_root", lambda: fake_project)
    result = CliRunner().invoke(
        main_app,
        [
            "db-registry",
            operation,
            "LOTTOLAB_TEST_DB",
            str(candidate) if operation == "install-read" else candidate.name,
        ],
        input="y\n",
    )

    assert result.exit_code == 0, result.output
    assert result.output.count("added_tables=extension_lineage") >= 2
    assert any(
        "status=RECORDED operation=" in line
        and "added_tables=extension_lineage" in line
        for line in result.output.splitlines()
    )
    row = json.loads(
        registry.changelog_path(fake_project).read_text(encoding="utf-8").splitlines()[-1]
    )
    assert row["added_tables"] == ["extension_lineage"]


@pytest.mark.parametrize("operation", ["install-read", "set-read"])
def test_read_switch_rejects_missing_old_tables_without_registry_write(
    operation: str,
    fake_project: Path,
    tmp_path: Path,
) -> None:
    _old_database, candidate = _prepare_cli_table_switch(
        fake_project,
        tmp_path,
        operation=operation,
        new_tables=("draws",),
    )
    registry_file = registry.registry_path(fake_project)
    changelog = registry.changelog_path(fake_project)
    before_registry = registry_file.read_bytes()
    before_changelog = changelog.read_bytes()

    with pytest.raises(registry.RegistryError, match="metadata") as error:
        if operation == "install-read":
            registry.install_read(fake_project, "LOTTOLAB_TEST_DB", candidate)
        else:
            registry.set_read(fake_project, "LOTTOLAB_TEST_DB", candidate.name)

    assert error.value.status == "DATABASE_TABLES_MISMATCH"
    assert registry_file.read_bytes() == before_registry
    assert changelog.read_bytes() == before_changelog


@pytest.mark.parametrize("operation", ["install-read", "set-read"])
def test_read_switch_rejects_removed_and_replaced_table(
    operation: str,
    fake_project: Path,
    tmp_path: Path,
) -> None:
    _old_database, candidate = _prepare_cli_table_switch(
        fake_project,
        tmp_path,
        operation=operation,
        new_tables=("draws", "renamed_metadata"),
    )

    with pytest.raises(registry.RegistryError, match="metadata") as error:
        if operation == "install-read":
            registry.install_read(fake_project, "LOTTOLAB_TEST_DB", candidate)
        else:
            registry.set_read(fake_project, "LOTTOLAB_TEST_DB", candidate.name)

    assert error.value.status == "DATABASE_TABLES_MISMATCH"


@pytest.mark.parametrize("operation", ["install-read", "set-read"])
def test_read_switch_with_identical_tables_records_none(
    operation: str,
    fake_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_database, candidate = _prepare_cli_table_switch(
        fake_project,
        tmp_path,
        operation=operation,
        new_tables=("draws", "metadata"),
    )
    monkeypatch.setattr(registry_cli, "canonical_project_root", lambda: fake_project)
    result = CliRunner().invoke(
        main_app,
        [
            "db-registry",
            operation,
            "LOTTOLAB_TEST_DB",
            str(candidate) if operation == "install-read" else candidate.name,
        ],
        input="y\n",
    )

    assert result.exit_code == 0, result.output
    assert result.output.count("added_tables=none") >= 2
    row = json.loads(
        registry.changelog_path(fake_project).read_text(encoding="utf-8").splitlines()[-1]
    )
    assert row["added_tables"] == []


def test_install_read_rejects_quick_check_failure(fake_project: Path, tmp_path: Path) -> None:
    _old_database, _source_database = _prepare_read_database_pair(fake_project, tmp_path)
    corrupt = tmp_path / "corrupt.sqlite3"
    corrupt.write_bytes(b"not a SQLite database")

    with pytest.raises(registry.RegistryError, match="quick_check failed") as error:
        registry.install_read(fake_project, "LOTTOLAB_TEST_DB", corrupt)

    assert error.value.status == "DATABASE_QUICK_CHECK_FAILED"


def test_install_read_rejects_insufficient_space_without_changes(
    fake_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    before_registry = registry.registry_path(fake_project).read_bytes()
    before_changelog = registry.changelog_path(fake_project).read_bytes()

    def no_available_disk(_directory: Path) -> int:
        return 1

    monkeypatch.setattr(registry, "_available_disk_bytes", no_available_disk)

    with pytest.raises(registry.RegistryError, match="insufficient free space") as error:
        registry.install_read(fake_project, "LOTTOLAB_TEST_DB", source_database)

    assert error.value.status == "INSUFFICIENT_DISK_SPACE"
    assert registry.registry_path(fake_project).read_bytes() == before_registry
    assert registry.changelog_path(fake_project).read_bytes() == before_changelog


def test_install_read_copy_hash_mismatch_removes_copy_and_preserves_registry(
    fake_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    before_registry = registry.registry_path(fake_project).read_bytes()
    before_changelog = registry.changelog_path(fake_project).read_bytes()
    directory = registry.database_directory(fake_project)
    before_names = {path.name for path in directory.iterdir()}
    real_database_sha256 = cast(
        Callable[[Path], str], registry.__dict__["_database_sha256"]
    )

    def mismatched_copy_sha256(path: Path) -> str:
        if path.parent == directory and path.name not in {"test.sqlite3"}:
            return "0" * 64
        return real_database_sha256(path)

    monkeypatch.setattr(registry, "_database_sha256", mismatched_copy_sha256)
    with pytest.raises(registry.RegistryError, match="SHA-256 does not match") as error:
        registry.install_read(fake_project, "LOTTOLAB_TEST_DB", source_database)

    assert error.value.status == "COPY_HASH_MISMATCH"
    assert registry.registry_path(fake_project).read_bytes() == before_registry
    assert registry.changelog_path(fake_project).read_bytes() == before_changelog
    assert {path.name for path in directory.iterdir() if path.name != "locks"} == before_names
    assert not (directory / "locks" / registry.LEASE_FILENAME).exists()
    assert registry.verify_registry(fake_project).status == "OK"


def test_install_read_changelog_failure_rolls_back_binding_and_copy(
    fake_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    registry_file = registry.registry_path(fake_project)
    changelog = registry.changelog_path(fake_project)
    before_registry = registry_file.read_bytes()
    before_changelog = changelog.read_bytes()
    directory = registry.database_directory(fake_project)
    before_names = {path.name for path in directory.iterdir()}

    def fail_changelog_append(
        _path: Path, _rows: tuple[dict[str, object], ...]
    ) -> None:
        raise registry.RegistryError("simulated changelog append failure")

    monkeypatch.setattr(registry, "_append_changelog", fail_changelog_append)
    with pytest.raises(registry.RegistryError, match="simulated changelog append failure"):
        registry.install_read(fake_project, "LOTTOLAB_TEST_DB", source_database)

    assert registry_file.read_bytes() == before_registry
    assert changelog.read_bytes() == before_changelog
    assert {path.name for path in directory.iterdir() if path.name != "locks"} == before_names
    assert not (directory / "locks" / registry.LEASE_FILENAME).exists()
    assert registry.verify_registry(fake_project).status == "OK"


def test_set_read_switches_back_to_existing_database(fake_project: Path, tmp_path: Path) -> None:
    old_database, _source_database = _prepare_read_database_pair(fake_project, tmp_path)
    replacement = _write_sqlite_database(
        registry.database_directory(fake_project) / "replacement.sqlite3"
    )
    registry_file = registry.registry_path(fake_project)
    current = json.loads(registry_file.read_text(encoding="utf-8"))
    current["read_databases"]["LOTTOLAB_TEST_DB"] = replacement.name
    registry_file.write_text(json.dumps(current, indent=2) + "\n", encoding="utf-8")
    current_hash = _registry_hash(fake_project)
    _write_log(fake_project, [_row("0" * 64, current_hash)])
    result = registry.set_read(
        fake_project,
        "LOTTOLAB_TEST_DB",
        old_database.name,
        task_id=TASK_ID,
    )

    parsed = json.loads(registry.registry_path(fake_project).read_text(encoding="utf-8"))
    assert parsed["read_databases"]["LOTTOLAB_TEST_DB"] == old_database.name
    assert old_database.is_file()
    assert result.operation == "set-read"
    assert registry.verify_registry(fake_project).status == "OK"
    row = cast(
        dict[str, object],
        json.loads(registry.changelog_path(fake_project).read_text(encoding="utf-8").splitlines()[-1]),
    )
    assert row["operation"] == "set-read"
    assert row["key"] == "LOTTOLAB_TEST_DB"
    assert row["old_database_filename"] == replacement.name
    assert row["new_database_filename"] == old_database.name
    assert row["old_database_sha256"] == hashlib.sha256(replacement.read_bytes()).hexdigest()
    assert row["new_database_sha256"] == hashlib.sha256(old_database.read_bytes()).hexdigest()
    assert row["confirmation"] == {
        "time_utc": row["time_utc"],
        "method": "interactive_terminal_y",
    }


def test_add_without_task_id_still_verifies_from_terminal_confirmation(fake_project: Path) -> None:
    before_hash = _registry_hash(fake_project)
    _write_log(fake_project, [_row("0" * 64, before_hash)])

    registry.add_writable(fake_project, "new.sqlite3")

    row = cast(
        dict[str, object],
        json.loads(registry.changelog_path(fake_project).read_text(encoding="utf-8").splitlines()[-1]),
    )
    assert row["task_id"] is None
    assert registry.verify_registry(fake_project).status == "OK"


def test_registry_hash_race_is_detected_before_replace(
    fake_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry_file = registry.registry_path(fake_project)
    before = _registry_hash(fake_project)
    _write_log(fake_project, [_row("0" * 64, before)])
    render_json = json.dumps

    def race_render(
        value: object,
        *,
        ensure_ascii: bool = True,
        sort_keys: bool = False,
        indent: int | str | None = None,
        separators: tuple[str, str] | None = None,
    ) -> str:
        rendered = render_json(
            value,
            ensure_ascii=ensure_ascii,
            sort_keys=sort_keys,
            indent=indent,
            separators=separators,
        )
        if isinstance(value, dict) and "writable_databases" in value:
            registry_file.write_bytes(registry_file.read_bytes() + b" ")
        return rendered

    monkeypatch.setattr(registry.json, "dumps", race_render)
    with pytest.raises(registry.RegistryError, match="registry changed after the preview"):
        registry.add_writable(
            fake_project,
            "new.sqlite3",
            task_id=TASK_ID,
        )

    assert registry.registry_path(fake_project).read_bytes().endswith(b" ")
    assert registry.verify_registry(fake_project).status == "UNRECORDED_CHANGE"


def test_crash_after_registry_replace_is_detected_by_verify(
    fake_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    before = _registry_hash(fake_project)
    _write_log(fake_project, [_row("0" * 64, before)])
    changelog = registry.changelog_path(fake_project)
    real_open = registry.os.open

    def fail_changelog_open(path: str | os.PathLike[str], flags: int, mode: int = 0o777) -> int:
        if Path(path) == changelog:
            raise OSError("simulated crash before changelog append")
        return real_open(path, flags, mode)

    monkeypatch.setattr(registry.os, "open", fail_changelog_open)
    with pytest.raises(registry.RegistryError, match="cannot open changelog for append"):
        registry.add_writable(
            fake_project,
            "new.sqlite3",
            task_id=TASK_ID,
        )

    assert registry.verify_registry(fake_project).status == "UNRECORDED_CHANGE"
    assert not (
        registry.database_directory(fake_project) / "locks" / registry.LEASE_FILENAME
    ).exists()


def test_partial_atomic_write_leaves_registry_unchanged(
    fake_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    registry_file = registry.registry_path(fake_project)
    original = registry_file.read_bytes()
    current_hash = hashlib.sha256(original).hexdigest()
    _write_log(fake_project, [_row("0" * 64, current_hash)])
    real_write = registry.os.write
    calls = 0

    def partial_then_fail(descriptor: int, payload: bytes | memoryview) -> int:
        nonlocal calls
        calls += 1
        if calls == 1:
            return real_write(descriptor, payload[:7])
        raise OSError("simulated partial write failure")

    monkeypatch.setattr(registry.os, "write", partial_then_fail)
    with pytest.raises(registry.RegistryError, match="simulated partial write failure"):
        registry.add_writable(
            fake_project,
            "new.sqlite3",
            task_id=TASK_ID,
        )

    assert registry_file.read_bytes() == original
    assert registry.verify_registry(fake_project).status == "OK"
    assert not list(registry_file.parent.glob(f".{registry.REGISTRY_FILENAME}.*.tmp"))


@pytest.mark.parametrize("invalid", ["disconnected", "wrong-final-hash"])
def test_backfill_rejects_disconnected_or_wrong_final_hash(
    invalid: str, fake_project: Path, tmp_path: Path
) -> None:
    current_hash = _registry_hash(fake_project)
    first = _valid_backfill_entry(current_hash)
    if invalid == "disconnected":
        second = {
            "time": "2026-11-05T09:48:00Z",
            "task_id": "SECOND_HISTORICAL_TASK",
            "before_sha256": "2" * 64,
            "after_sha256": current_hash,
            "evidence": ["evidence/second.txt"],
            "status": "RECORDED",
        }
        entries = [first, second]
    else:
        first["after_sha256"] = "f" * 64
        entries = [first]
    entries_file = tmp_path / "entries.json"
    entries_file.write_text(json.dumps(entries), encoding="utf-8")

    with pytest.raises(registry.RegistryError, match=r"backfill|after_sha256"):
        registry.backfill_changelog(
            fake_project,
            entries_file,
            task_id=TASK_ID,
            authorization_file=_authorization(tmp_path),
        )

    assert registry.verify_registry(fake_project).status == "NO_CHANGELOG"


def test_backfill_appends_normalized_entry_without_changing_registry(
    fake_project: Path, tmp_path: Path
) -> None:
    registry_file = registry.registry_path(fake_project)
    original = registry_file.read_bytes()
    current_hash = hashlib.sha256(original).hexdigest()
    entries_file = tmp_path / "entries.json"
    entries_file.write_text(json.dumps([_valid_backfill_entry(current_hash)]), encoding="utf-8")

    result = registry.backfill_changelog(
        fake_project,
        entries_file,
        task_id=TASK_ID,
        authorization_file=_authorization(tmp_path),
    )

    row = cast(dict[str, object], json.loads(registry.changelog_path(fake_project).read_text()))
    assert result.entries_written == 1
    assert registry_file.read_bytes() == original
    assert registry.verify_registry(fake_project).status == "OK"
    assert row["time_utc"] == "2026-11-04T09:30:00Z"
    assert row["task_id"] == "HISTORICAL_TASK"
    assert row["authorized_by_task_id"] == TASK_ID
    assert row["status"] == "RECORDED"
    assert row["evidence"] == ["evidence/old-change.txt"]
    assert set(row) >= {
        "time_utc",
        "task_id",
        "file",
        "operation",
        "before_sha256",
        "after_sha256",
        "authorization_path",
        "tool",
        "status",
        "evidence",
        "note",
    }


def test_cli_add_remove_and_backfill_commands_exit_zero(
    fake_project: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current_hash = _registry_hash(fake_project)
    _write_log(fake_project, [_row("0" * 64, current_hash)])
    auth = _authorization(tmp_path)
    monkeypatch.setattr(registry_cli, "canonical_project_root", lambda: fake_project)
    runner = CliRunner()

    monkeypatch.setattr(registry, "_read_terminal_confirmation", _confirm_from_stdin)

    added = runner.invoke(
        main_app,
        [
            "db-registry",
            "add-writable",
            "cli.sqlite3",
        ],
        input="y\n",
    )
    assert added.exit_code == 0
    assert "operation=add" in added.stdout
    assert "task_id=null" in added.stdout

    removed = runner.invoke(
        main_app,
        [
            "db-registry",
            "remove-writable",
            "cli.sqlite3",
            "--task-id",
            TASK_ID,
        ],
        input="y\n",
    )
    assert removed.exit_code == 0
    assert "operation=remove" in removed.stdout

    current_hash = _registry_hash(fake_project)
    entries_file = tmp_path / "entries-cli.json"
    entries_file.write_text(
        json.dumps(
            [
                {
                    "time": "2026-11-06T00:00:00Z",
                    "task_id": "CLI_HISTORY",
                    "before_sha256": current_hash,
                    "after_sha256": current_hash,
                    "evidence": ["evidence/cli.txt"],
                    "status": "RECORDED",
                }
            ]
        ),
        encoding="utf-8",
    )
    backfilled = runner.invoke(
        main_app,
        [
            "db-registry",
            "backfill",
            "--entries",
            str(entries_file),
            "--task-id",
            TASK_ID,
            "--authorization-file",
            str(auth),
        ],
    )
    assert backfilled.exit_code == 0
    assert "operation=backfill" in backfilled.stdout
    assert registry.verify_registry(fake_project).status == "OK"


def test_cli_install_read_and_set_read_commands(
    fake_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    monkeypatch.setattr(registry_cli, "canonical_project_root", lambda: fake_project)
    monkeypatch.setattr(registry, "_read_terminal_confirmation", _confirm_from_stdin)
    runner = CliRunner()

    installed = runner.invoke(
        main_app,
        ["db-registry", "install-read", "LOTTOLAB_TEST_DB", str(source_database)],
        input="y\n",
    )
    assert installed.exit_code == 0
    assert "operation=install-read" in installed.stdout
    assert "new sha256:" in installed.stdout
    current = json.loads(registry.registry_path(fake_project).read_text(encoding="utf-8"))
    assert current["read_databases"]["LOTTOLAB_TEST_DB"] != old_database.name

    switched_back = runner.invoke(
        main_app,
        ["db-registry", "set-read", "LOTTOLAB_TEST_DB", old_database.name],
        input="y\n",
    )
    assert switched_back.exit_code == 0
    assert "operation=set-read" in switched_back.stdout
    current = json.loads(registry.registry_path(fake_project).read_text(encoding="utf-8"))
    assert current["read_databases"]["LOTTOLAB_TEST_DB"] == old_database.name
    assert registry.verify_registry(fake_project).status == "OK"


def test_cli_install_read_same_content_reports_already_installed(
    fake_project: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _old_database, source_database = _prepare_read_database_pair(fake_project, tmp_path)
    registry.install_read(fake_project, "LOTTOLAB_TEST_DB", source_database)
    monkeypatch.setattr(registry_cli, "canonical_project_root", lambda: fake_project)
    monkeypatch.setattr(project_database_paths, "PROJECT_ROOT", fake_project)

    result = CliRunner().invoke(
        main_app,
        ["db-registry", "install-read", "LOTTOLAB_TEST_DB", str(source_database)],
        input="y\n",
    )

    current_filename = json.loads(
        registry.registry_path(fake_project).read_text(encoding="utf-8")
    )["read_databases"]["LOTTOLAB_TEST_DB"]
    assert result.exit_code == 0, result.output
    assert "ALREADY_INSTALLED" in result.output
    assert current_filename in result.output


def test_cli_write_lease_conflict_uses_dedicated_exit_code(
    fake_project: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    current_hash = _registry_hash(fake_project)
    _write_log(fake_project, [_row("0" * 64, current_hash)])
    locks = registry.database_directory(fake_project) / "locks"
    locks.mkdir()
    lease = locks / registry.LEASE_FILENAME
    lease.write_text('{"task_id":"OTHER","mode":"WRITE"}\\n', encoding="utf-8")
    monkeypatch.setattr(registry_cli, "canonical_project_root", lambda: fake_project)

    result = CliRunner().invoke(
        main_app,
        [
            "db-registry",
            "add-writable",
            "new.sqlite3",
            "--task-id",
            TASK_ID,
        ],
    )

    assert result.exit_code == 75
    assert "WAITING_ON_LEASE" in result.output
    assert '"task_id":"OTHER"' in result.output
    assert lease.exists()


@pytest.mark.parametrize(
    ("state", "expected_code"),
    [
        ("OK", 0),
        ("UNRECORDED_CHANGE", 2),
        ("NO_CHANGELOG", 3),
        ("BROKEN_CHAIN", 4),
    ],
)
def test_cli_verify_exit_codes(
    state: str,
    expected_code: int,
    fake_project: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    current_hash = _registry_hash(fake_project)
    changelog = registry.changelog_path(fake_project)
    if state == "OK":
        _write_log(fake_project, [_row("0" * 64, current_hash)])
    elif state == "UNRECORDED_CHANGE":
        _write_log(fake_project, [_row("0" * 64, "1" * 64)])
    elif state == "BROKEN_CHAIN":
        changelog.write_text("{invalid-json}\n", encoding="utf-8")

    monkeypatch.setattr(registry_cli, "canonical_project_root", lambda: fake_project)
    result = CliRunner().invoke(main_app, ["db-registry", "verify"])

    assert result.exit_code == expected_code
    assert f"status={state}" in result.stdout
    assert "registry_sha256=" in result.stdout
    assert "changelog_after_sha256=" in result.stdout
    assert "task_id=" in result.stdout
    assert not (registry.database_directory(fake_project) / "locks").exists()
