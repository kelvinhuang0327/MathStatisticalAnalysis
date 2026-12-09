from __future__ import annotations

import hashlib
import sqlite3
import subprocess
import sys
from pathlib import Path

import pytest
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


def test_execute_refuses_noninteractive_terminal() -> None:
    result = subprocess.run(
        [sys.executable, "tools/msa_sync_draws.py", "--execute"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "requires an interactive terminal" in result.stderr
