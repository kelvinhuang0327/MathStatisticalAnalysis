from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
import tools.msa_sync_draws as sync
from tools.msa_sync_draws import (
    Draw,
    build_import_result,
    confirm_interactively,
    execute_sync,
)

from lottolab.infrastructure.persistence.draw_schema import LocalDataPaths, initialize_schema
from lottolab.infrastructure.persistence.repositories import SQLiteDrawDataRepository


def _source() -> dict[tuple[str, str], Draw]:
    return {
        ("BIG_LOTTO", "115000001"): Draw("2026-12-01", (1, 2, 3, 4, 5, 6), (7,)),
        ("DAILY_539", "115000002"): Draw("2026-12-02", (1, 2, 3, 4, 5), ()),
        ("POWER_LOTTO", "115000003"): Draw("2026-12-03", (1, 2, 3, 4, 5, 6), (7,)),
    }


def _target(tmp_path: Path) -> Path:
    target = tmp_path / "lottolab.db"
    initialize_schema(LocalDataPaths(tmp_path, target))
    return target


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_sync_appends_missing_draws_and_second_run_is_idempotent(tmp_path: Path) -> None:
    target = _target(tmp_path)
    source = _source()
    existing = {("BIG_LOTTO", "115000001"): source[("BIG_LOTTO", "115000001")]}
    repository = SQLiteDrawDataRepository(LocalDataPaths(tmp_path, target))
    repository.apply_valid_import(
        build_import_result(existing, "BIG_LOTTO", [(key, draw) for key, draw in existing.items()])
    )
    with sqlite3.connect(target.as_uri() + "?mode=ro", uri=True) as connection:
        before_row = connection.execute(
            "SELECT id,draw_date,main_numbers_json,special_numbers_json,"
            "normalized_record_hash,created_at,updated_at FROM draws "
            "WHERE lottery_type='BIG_LOTTO' AND draw_number='115000001'"
        ).fetchone()
    before_bytes = target.read_bytes()
    inserted, backup = execute_sync(source, target, tmp_path / "scratch", confirm=lambda _: True)
    assert inserted == 2
    assert backup is not None and backup.is_file()
    assert backup.read_bytes() == before_bytes
    before_repeat = _digest(target)
    repeated, no_backup = execute_sync(
        source,
        target,
        tmp_path / "scratch",
        confirm=lambda _: pytest.fail("prompted on empty diff"),
    )
    assert repeated == 0
    assert no_backup is None
    assert _digest(target) == before_repeat
    with sqlite3.connect(target.as_uri() + "?mode=ro", uri=True) as connection:
        after_row = connection.execute(
            "SELECT id,draw_date,main_numbers_json,special_numbers_json,"
            "normalized_record_hash,created_at,updated_at FROM draws "
            "WHERE lottery_type='BIG_LOTTO' AND draw_number='115000001'"
        ).fetchone()
        count = connection.execute(
            "SELECT COUNT(*) FROM draws WHERE lottery_type=? AND draw_number=?",
            ("BIG_LOTTO", "115000001"),
        ).fetchone()[0]
    assert count == 1
    assert after_row == before_row


def test_declined_confirmation_does_not_write_or_create_backup(tmp_path: Path) -> None:
    target = _target(tmp_path)
    before = _digest(target)
    inserted, backup = execute_sync(
        _source(), target, tmp_path / "scratch", confirm=lambda _: False
    )
    assert inserted == 0
    assert backup is None
    assert _digest(target) == before
    assert not (tmp_path / "scratch").exists()


def test_confirmation_accepts_only_y(monkeypatch: pytest.MonkeyPatch) -> None:
    for answer, expected in (("y", True), ("Y", False), ("yes", False), ("n", False)):

        def answer_input(_prompt: str, value: str = answer) -> str:
            return value

        monkeypatch.setattr("builtins.input", answer_input)
        assert confirm_interactively("confirm") is expected


def test_conflict_stops_before_backup_and_leaves_database_unchanged(tmp_path: Path) -> None:
    target = _target(tmp_path)
    conflicting = {("BIG_LOTTO", "115000001"): Draw("2026-12-02", (1, 2, 3, 4, 5, 6), (7,))}
    SQLiteDrawDataRepository(LocalDataPaths(tmp_path, target)).apply_valid_import(
        build_import_result(
            conflicting,
            "BIG_LOTTO",
            [(key, value) for key, value in conflicting.items()],
        )
    )
    source = _source()
    before = _digest(target)
    with pytest.raises(ValueError, match="conflicts found"):
        execute_sync(
            source,
            target,
            tmp_path / "scratch",
            confirm=lambda _: pytest.fail("prompted"),
        )
    assert _digest(target) == before
    assert not (tmp_path / "scratch").exists()


def test_readback_mismatch_restores_database_byte_for_byte(tmp_path: Path) -> None:
    target = _target(tmp_path)
    before_bytes = target.read_bytes()

    def reject_readback(_path: Path, _expected: dict[tuple[str, str], Draw]) -> None:
        raise RuntimeError("simulated read-back mismatch")

    with pytest.raises(RuntimeError, match="simulated read-back mismatch"):
        execute_sync(
            _source(), target, tmp_path / "scratch", confirm=lambda _: True, verify=reject_readback
        )
    assert target.read_bytes() == before_bytes
    backups = list((tmp_path / "scratch" / "draw-sync-backups").glob("*.sqlite3"))
    assert len(backups) == 1
    assert backups[0].read_bytes() == before_bytes


def test_execute_refuses_noninteractive_terminal(tmp_path: Path) -> None:
    result = subprocess.run(
        [
            sys.executable,
            "tools/msa_sync_draws.py",
            "--source",
            str(tmp_path / "stage.db"),
            "--execute",
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "requires an interactive terminal" in result.stderr


def _staged(path: Path, source: dict[tuple[str, str], Draw]) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT, "
            "main_numbers_json TEXT, special_numbers_json TEXT)"
        )
        conn.executemany(
            "INSERT INTO draws VALUES (?, ?, ?, ?, ?)",
            [
                (game, number, draw.date, json.dumps(draw.main), json.dumps(draw.special))
                for (game, number), draw in source.items()
            ],
        )


def _project(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    directory = tmp_path / "data" / "databases"
    directory.mkdir(mode=0o700, parents=True)
    target = _target(directory)
    (directory / "database-locations.json").write_text(
        json.dumps(
            {
                "read_databases": {
                    "LOTTOLAB_REPLAY_BACKFILL_DB": "backfill.db",
                    "LOTTOLAB_T539_HISTORICAL_DB": "historical.db",
                    "LOTTOLAB_P638_CURRENT_REPLAY_DB": "replay.db",
                }
            }
        )
    )
    for name, sql in (
        (
            "backfill.db",
            "CREATE TABLE replay_backfill_targets (lottery_type, target_draw_id, "
            "target_draw_date, actual_main_numbers_json, actual_special_numbers_json)",
        ),
        (
            "historical.db",
            "CREATE TABLE source_draws (lottery_type, draw_id, draw_date, main_numbers_json)",
        ),
        (
            "replay.db",
            "CREATE TABLE draws (draw_number, draw_date, main_numbers_json, second_number)",
        ),
    ):
        with sqlite3.connect(directory / name) as conn:
            conn.execute(sql)
    monkeypatch.setattr(sync, "_project_root", lambda: tmp_path)
    return directory, target


def _run_main(monkeypatch: pytest.MonkeyPatch, *args: str) -> int:
    monkeypatch.setattr(sys, "argv", ["msa_sync_draws.py", *args])
    return sync.main()


def test_default_source_is_unchanged(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _project(tmp_path, monkeypatch)
    seen: list[Path] = []

    def fake_report(path: Path, _directory: Path) -> tuple[dict[tuple[str, str], Draw], list[str]]:
        seen.append(path)
        return {}, []

    monkeypatch.setattr(sync, "report", fake_report)
    assert _run_main(monkeypatch) == 0
    assert seen == [Path.home() / "Library/Application Support/LottoLab/lottolab.db"]


def test_source_preview_and_conflict(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    directory, target = _project(tmp_path, monkeypatch)
    source_path = tmp_path / "stage.db"
    rows = _source()
    _staged(source_path, rows)
    assert _run_main(monkeypatch, "--source", str(source_path)) == 0
    captured = capsys.readouterr()
    assert f"SOURCE database: {source_path}" in captured.out
    assert "DAILY_539: 1 missing" in captured.out
    assert "POWER_LOTTO: 1 missing" in captured.out
    assert "CONFLICT" not in captured.err
    changed = {("DAILY_539", "115000002"): Draw("2026-12-02", (2, 3, 4, 5, 6), ())}
    SQLiteDrawDataRepository(LocalDataPaths(directory, target)).apply_valid_import(
        build_import_result(changed, "DAILY_539", list(changed.items()))
    )
    assert _run_main(monkeypatch, "--source", str(source_path)) == 1
    assert "CONFLICT" in capsys.readouterr().err


@pytest.mark.parametrize(
    "schema, expected",
    [
        ("CREATE TABLE other (id)", "missing draws table"),
        (
            "CREATE TABLE draws (lottery_type TEXT)",
            "draw_date, draw_number, main_numbers_json, special_numbers_json",
        ),
    ],
)
def test_invalid_source_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    schema: str,
    expected: str,
) -> None:
    _project(tmp_path, monkeypatch)
    path = tmp_path / "invalid.db"
    with sqlite3.connect(path) as conn:
        conn.execute(schema)
    assert _run_main(monkeypatch, "--source", str(path)) == 1
    assert expected in capsys.readouterr().err


def test_source_must_be_a_distinct_regular_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _, target = _project(tmp_path, monkeypatch)
    for path, message in (
        (tmp_path / "absent", "regular file"),
        (tmp_path, "regular file"),
        (target, "same file"),
    ):
        assert _run_main(monkeypatch, "--source", str(path)) == 1
        assert message in capsys.readouterr().err
    alias = tmp_path / "alias.db"
    alias.symlink_to(target)
    assert _run_main(monkeypatch, "--source", str(alias)) == 1
    assert "same file" in capsys.readouterr().err


@pytest.mark.parametrize("answer, expected", [("y", 3), ("n", 0)])
def test_chosen_source_execute_confirmation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: str, expected: int
) -> None:
    directory, target = _project(tmp_path, monkeypatch)
    source_path = tmp_path / "stage.db"
    _staged(source_path, _source())
    before = target.read_bytes()
    prompts: list[str] = []
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setattr(sync, "project_database_directory", lambda: directory)

    def registry_ok(_path: Path) -> object:
        return type("Registry", (), {"status": "OK"})()

    def write_ready(_path: Path) -> None:
        pass

    monkeypatch.setattr(sync, "verify_registry", registry_ok)
    monkeypatch.setattr(sync, "require_project_database_write_ready", write_ready)

    def input_answer(prompt: str) -> str:
        prompts.append(prompt)
        return answer

    monkeypatch.setattr("builtins.input", input_answer)
    assert _run_main(monkeypatch, "--source", str(source_path), "--execute") == 0
    assert str(source_path) in prompts[0]
    assert _digest(source_path) in prompts[0]
    assert "DAILY_539: 1 new draws; range: 115000002-115000002" in prompts[0]
    with sqlite3.connect(target.as_uri() + "?mode=ro", uri=True) as conn:
        assert conn.execute("SELECT COUNT(*) FROM draws").fetchone()[0] == expected
    if answer == "n":
        assert target.read_bytes() == before
    else:
        backups = list(
            (tmp_path / ".task-data/_scratch/draw-sync/draw-sync-backups").glob("*.sqlite3")
        )
        assert len(backups) == 1 and backups[0].read_bytes() == before


def test_chosen_source_mid_write_failure_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, target = _project(tmp_path, monkeypatch)
    source_path = tmp_path / "stage.db"
    _staged(source_path, _source())
    source, conflicts = sync.report(source_path, directory)
    assert not conflicts
    before = target.read_bytes()
    original = SQLiteDrawDataRepository.apply_valid_import
    calls = 0

    def fail_second(self: SQLiteDrawDataRepository, result: sync.DrawCsvParseResult) -> object:
        nonlocal calls
        calls += 1
        if calls == 2:
            raise RuntimeError("simulated mid-write failure")
        return original(self, result)

    monkeypatch.setattr(SQLiteDrawDataRepository, "apply_valid_import", fail_second)
    with pytest.raises(RuntimeError, match="mid-write failure"):
        execute_sync(
            source, target, tmp_path / "scratch", confirm=lambda _: True, source_path=source_path
        )
    assert calls == 2
    assert target.read_bytes() == before
    backups = list((tmp_path / "scratch/draw-sync-backups").glob("*.sqlite3"))
    assert len(backups) == 1 and backups[0].read_bytes() == before
