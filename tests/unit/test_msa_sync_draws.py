from __future__ import annotations

import hashlib
import json
import sqlite3
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import cast

import pytest
import tools.msa_sync_draws as sync
from tests.msa_tool_version_support import stub_official_tool_version
from tools.msa_sync_draws import (
    Draw,
    build_import_result,
    confirm_interactively,
    execute_sync,
)

from lottolab.infrastructure.persistence.draw_schema import LocalDataPaths, initialize_schema
from lottolab.infrastructure.persistence.repositories import SQLiteDrawDataRepository

ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def stub_local_tool_version_check(monkeypatch: pytest.MonkeyPatch) -> None:
    stub_official_tool_version(monkeypatch, sync)


def _run_cli_without_live_version_check(*arguments: str) -> subprocess.CompletedProcess[str]:
    command = (
        "from tools import msa_sync_draws; "
        "msa_sync_draws.check_official_tool_version = lambda *_args, **_kwargs: 0; "
        "raise SystemExit(msa_sync_draws.main())"
    )
    return subprocess.run(
        [sys.executable, "-B", "-c", command, *arguments],
        cwd=ROOT,
        capture_output=True,
        text=True,
        check=False,
    )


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


def _logical_snapshot(path: Path) -> tuple[str, ...]:
    with sqlite3.connect(path) as connection:
        return tuple(connection.iterdump())


def _draw_snapshot(path: Path) -> dict[tuple[str, str], Draw]:
    with sqlite3.connect(path) as connection:
        rows = connection.execute(
            "SELECT lottery_type,draw_number,draw_date,main_numbers_json,special_numbers_json "
            "FROM draws"
        ).fetchall()
    return {
        (str(game), str(number)): Draw(
            str(draw_date),
            tuple(json.loads(main)),
            tuple(json.loads(special)),
        )
        for game, number, draw_date, main, special in rows
    }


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
    before_snapshot = _logical_snapshot(target)
    inserted, backup = execute_sync(source, target, tmp_path / "scratch", confirm=lambda _: True)
    assert inserted == 2
    assert backup is not None and backup.is_file()
    assert _logical_snapshot(backup) == before_snapshot
    with sqlite3.connect(backup) as connection:
        assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]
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
        provenance = connection.execute(
            "SELECT source_name, source_reference FROM draws "
            "WHERE lottery_type='DAILY_539' AND draw_number='115000002'"
        ).fetchone()
    assert count == 1
    assert after_row == before_row
    assert provenance == (
        "official_scheduler_database",
        "sqlite:official-scheduler/draws/DAILY_539/115000002",
    )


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
    for answer, expected in (
        ("y", True),
        ("Y", False),
        ("yes", False),
        ("n", False),
        (" y ", False),
    ):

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


def test_readback_mismatch_restores_logical_database_snapshot(tmp_path: Path) -> None:
    target = _target(tmp_path)
    before_snapshot = _logical_snapshot(target)

    def reject_readback(_path: Path, _expected: dict[tuple[str, str], Draw]) -> None:
        raise RuntimeError("simulated read-back mismatch")

    with pytest.raises(RuntimeError, match="simulated read-back mismatch"):
        execute_sync(
            _source(), target, tmp_path / "scratch", confirm=lambda _: True, verify=reject_readback
        )
    assert _logical_snapshot(target) == before_snapshot
    backups = list((tmp_path / "scratch" / "draw-sync-backups").glob("*.sqlite3"))
    assert len(backups) == 1
    assert _logical_snapshot(backups[0]) == before_snapshot


def test_online_backups_validate_wal_database_while_connection_remains_open(
    tmp_path: Path,
) -> None:
    target = _target(tmp_path)
    scratch = tmp_path / "scratch"
    with sqlite3.connect(target) as writer:
        assert writer.execute("PRAGMA journal_mode=WAL").fetchone() == ("wal",)
        writer.execute("CREATE TABLE backup_probe (value TEXT NOT NULL)")
        writer.execute("INSERT INTO backup_probe VALUES ('committed in WAL')")
        writer.commit()

        module_namespace = vars(sync)
        backup_functions = (
            cast(Callable[[Path, Path], Path], module_namespace["_backup_database"]),
            cast(Callable[[Path, Path], Path], module_namespace["_backup_live_database"]),
        )
        for backup_function in backup_functions:
            backup = backup_function(target, scratch)
            with sqlite3.connect(backup) as connection:
                assert connection.execute("PRAGMA quick_check").fetchall() == [("ok",)]
                assert connection.execute("SELECT value FROM backup_probe").fetchall() == [
                    ("committed in WAL",)
                ]


def test_sync_draws_has_no_sqlite_copy2_calls() -> None:
    source = Path(sync.__file__).read_text(encoding="utf-8")
    assert "copy2(" not in source


@pytest.mark.parametrize("mode", ["--source", "--relabel-source"])
def test_execute_refuses_noninteractive_terminal(tmp_path: Path, mode: str) -> None:
    result = _run_cli_without_live_version_check(
        mode, str(tmp_path / "stage.db"), "--execute"
    )
    assert result.returncode != 0
    assert "requires an interactive terminal" in result.stderr


def test_sync_scheduler_execute_refuses_noninteractive_terminal() -> None:
    result = _run_cli_without_live_version_check("--sync-scheduler", "--execute")
    assert result.returncode != 0
    assert "requires an interactive terminal" in result.stderr


def test_official_apply_alias_refuses_noninteractive_terminal() -> None:
    result = _run_cli_without_live_version_check("--official", "--apply")

    assert result.returncode != 0
    assert "--apply/--execute requires an interactive terminal" in result.stderr


def _staged(path: Path, source: dict[tuple[str, str], Draw]) -> None:
    with sqlite3.connect(path) as conn:
        conn.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT, "
            "main_numbers_json TEXT, special_numbers_json TEXT, source_name TEXT)"
        )
        conn.execute(
            "CREATE TABLE ingestion_runs (lottery_type TEXT, operation_type TEXT, "
            "status TEXT, source_filename TEXT)"
        )
        conn.executemany(
            "INSERT INTO ingestion_runs VALUES (?, 'IMPORT', 'COMPLETED', ?)",
            [(game, "taiwan_lottery_official_api") for game in sync.GAMES],
        )
        conn.executemany(
            "INSERT INTO draws VALUES (?, ?, ?, ?, ?, ?)",
            [
                (
                    game,
                    number,
                    draw.date,
                    json.dumps(draw.main),
                    json.dumps(draw.special),
                    "TAIWAN_LOTTERY_OFFICIAL_API",
                )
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


def _seed(path: Path, rows: dict[tuple[str, str], Draw]) -> None:
    repository = SQLiteDrawDataRepository(LocalDataPaths(path.parent, path))
    for game in sync.GAMES:
        selected = [(key, draw) for key, draw in rows.items() if key[0] == game]
        if selected:
            repository.apply_valid_import(build_import_result(rows, game, selected))


def _scheduler_sync_databases(tmp_path: Path) -> tuple[Path, Path]:
    source = _target(tmp_path / "data" / "databases")
    _seed(source, _source())
    scheduler = _target(tmp_path / "scheduler")
    _seed(scheduler, {key: draw for key, draw in _source().items() if key[0] == "BIG_LOTTO"})
    return source, scheduler


def _recent_draw_database(tmp_path: Path) -> Path:
    database = _target(tmp_path)
    anchors = {
        ("BIG_LOTTO", "115000112"): Draw("2026-12-08", (7, 12, 13, 40, 44, 45), (33,)),
        ("DAILY_539", "115000296"): Draw("2026-12-08", (5, 14, 21, 23, 30), ()),
        ("POWER_LOTTO", "115000098"): Draw("2026-12-08", (3, 8, 12, 17, 21, 32), (4,)),
    }
    repository = SQLiteDrawDataRepository(LocalDataPaths(tmp_path, database))
    for game in sync.GAMES:
        selected = [(key, draw) for key, draw in anchors.items() if key[0] == game]
        if selected:
            repository.apply_valid_import(build_import_result(anchors, game, selected))
    return database


def _offline_official_fixture(directory: Path, *, invalid_daily: bool = False) -> Path:
    directory.mkdir()
    page = (
        Path(__file__).resolve().parents[1]
        / "fixtures/official_draws/2026-12-14/result_all.html"
    )
    (directory / "result_all.html").write_bytes(page.read_bytes())
    responses: dict[str, dict[str, object]] = {
        "api_big_lotto.json": {
            "rtCode": 0,
            "rtMsg": "OK",
            "content": {
                "lotto649Res": [
                    {
                        "period": 115000113,
                        "lotteryDate": "2026-12-11T00:00:00",
                        "drawNumberSize": [8, 21, 25, 39, 48, 49, 38],
                    }
                ]
            },
        },
        "api_power_lotto.json": {
            "rtCode": 0,
            "rtMsg": "OK",
            "content": {
                "superLotto638Res": [
                    {
                        "period": 115000099,
                        "lotteryDate": "2026-12-10T00:00:00",
                        "drawNumberSize": [7, 15, 18, 19, 20, 25, 3],
                    }
                ]
            },
        },
        "api_daily_539.json": {
            "rtCode": 0,
            "rtMsg": "OK",
            "content": {
                "daily539Res": [
                    {
                        "period": 115000297,
                        "lotteryDate": "2026-12-09T00:00:00",
                        "drawNumberSize": [10, 11, 12, 25, 26],
                    },
                    {
                        "period": 115000298,
                        "lotteryDate": "2026-12-10T00:00:00",
                        "drawNumberSize": [2, 14, 30, 32, 39],
                    },
                    {
                        "period": 115000299,
                        "lotteryDate": "2026-12-11T00:00:00",
                        "drawNumberSize": [28, 29, 31, 36, 37],
                    },
                    {
                        "period": 115000300,
                        "lotteryDate": "2026-12-12T00:00:00",
                        "drawNumberSize": [12, 16, 30, 32, 33],
                    },
                ]
            },
        },
    }
    if invalid_daily:
        response = responses["api_daily_539.json"]
        content = cast(dict[str, object], response["content"])
        rows = cast(list[object], content["daily539Res"])
        first_row = cast(dict[str, object], rows[0])
        first_row["drawNumberSize"] = [10, 11, 12, 25, 40]
    for filename, payload in responses.items():
        (directory / filename).write_text(json.dumps(payload), encoding="utf-8")
    return directory


def test_official_fixture_preview_lists_missing_periods_without_writing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    database = _recent_draw_database(tmp_path / "copy")
    fixtures = _offline_official_fixture(tmp_path / "official-fixtures")
    before = _digest(database)
    monkeypatch.setattr(sync, "_project_root", lambda: tmp_path)

    assert (
        _run_main(
            monkeypatch,
            "--official",
            "--database",
            str(database),
            "--as-of",
            "2026-12-14",
            "--offline-fixture-dir",
            str(fixtures),
        )
        == 0
    )

    output = capsys.readouterr().out
    assert 'BIG_LOTTO: to_append=1 periods=["115000113"]' in output
    assert (
        'DAILY_539: to_append=4 periods=["115000297", "115000298", "115000299", '
        '"115000300"]'
    ) in output
    assert 'POWER_LOTTO: to_append=1 periods=["115000099"]' in output
    assert "PREVIEW only; no database was written" in output
    assert _digest(database) == before


def test_official_fixture_rejects_invalid_game_before_any_database_write(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    database = _recent_draw_database(tmp_path / "copy")
    fixtures = _offline_official_fixture(
        tmp_path / "bad-official-fixtures",
        invalid_daily=True,
    )
    before = _digest(database)
    monkeypatch.setattr(sync, "_project_root", lambda: tmp_path)

    assert (
        _run_main(
            monkeypatch,
            "--official",
            "--database",
            str(database),
            "--as-of",
            "2026-12-14",
            "--offline-fixture-dir",
            str(fixtures),
        )
        == 1
    )

    assert _digest(database) == before


def test_default_direction_previews_project_to_scheduler(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source, scheduler = _scheduler_sync_databases(tmp_path)
    monkeypatch.setattr(sync, "_project_root", lambda: tmp_path)
    monkeypatch.setattr(sync, "project_database_directory", lambda: source.parent)
    monkeypatch.setattr(sync, "_scheduler_database_path", lambda: scheduler)
    source_before = _digest(source)
    before = _digest(scheduler)

    assert _run_main(monkeypatch) == 0

    assert "DAILY_539: project_periods=1 scheduler_periods=0 to_append=1" in (
        capsys.readouterr().out
    )
    assert _digest(source) == source_before
    assert _digest(scheduler) == before


def test_sync_scheduler_preview_is_read_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    source, scheduler = _scheduler_sync_databases(tmp_path)
    monkeypatch.setattr(sync, "_project_root", lambda: tmp_path)
    monkeypatch.setattr(sync, "project_database_directory", lambda: source.parent)
    monkeypatch.setattr(sync, "_scheduler_database_path", lambda: scheduler)
    source_before = _digest(source)
    before = _digest(scheduler)

    assert _run_main(monkeypatch, "--sync-scheduler") == 0

    output = capsys.readouterr().out
    assert "SOURCE canonical project database:" in output
    assert "DAILY_539: project_periods=1 scheduler_periods=0 to_append=1" in output
    assert (
        "DAILY_539: project_periods=1 scheduler_periods=0 to_append=1 "
        'to_append_periods=["115000002"]'
    ) in output
    assert "POWER_LOTTO: project_periods=1 scheduler_periods=0 to_append=1" in output
    assert (
        "POWER_LOTTO: project_periods=1 scheduler_periods=0 to_append=1 "
        'to_append_periods=["115000003"]'
    ) in output
    assert "main=" not in output
    assert _digest(source) == source_before
    assert _digest(scheduler) == before


def test_sync_scheduler_appends_from_project_with_backup(tmp_path: Path) -> None:
    source, scheduler = _scheduler_sync_databases(tmp_path)
    confirmed: list[str] = []

    inserted, backup = sync.execute_scheduler_sync(
        source,
        scheduler,
        tmp_path / "scratch",
        confirm=lambda prompt: confirmed.append(prompt) or True,
    )

    assert inserted == 2
    assert backup is not None and backup.is_file()
    assert len(confirmed) == 1
    assert "Append 2 canonical project draws" in confirmed[0]
    assert _draw_snapshot(scheduler) == _draw_snapshot(source)
    with sqlite3.connect(scheduler) as connection:
        imported = connection.execute(
            "SELECT COUNT(*) FROM draws WHERE source_name = ?",
            (sync.PROJECT_DATABASE_SOURCE_NAME,),
        ).fetchone()[0]
    assert imported == 2


def test_sync_scheduler_stops_on_scheduler_only_draws(tmp_path: Path) -> None:
    source, scheduler = _scheduler_sync_databases(tmp_path)
    before = _digest(scheduler)
    extra = {("DAILY_539", "115000004"): Draw("2026-12-04", (1, 2, 3, 4, 5), ())}
    _seed(scheduler, extra)
    before_with_extra = _digest(scheduler)

    with pytest.raises(ValueError, match="absent from the canonical project database"):
        sync.execute_scheduler_sync(
            source,
            scheduler,
            tmp_path / "scratch",
            confirm=lambda _: pytest.fail("prompted despite scheduler-only draws"),
        )

    assert _digest(scheduler) == before_with_extra
    assert before != before_with_extra


def test_sync_scheduler_stops_on_conflicting_draw(tmp_path: Path) -> None:
    source, scheduler = _scheduler_sync_databases(tmp_path)
    changed = {("DAILY_539", "115000002"): Draw("2026-12-02", (2, 3, 4, 5, 6), ())}
    _seed(scheduler, changed)
    before = _digest(scheduler)

    with pytest.raises(ValueError, match="draw conflicts found"):
        sync.execute_scheduler_sync(
            source,
            scheduler,
            tmp_path / "scratch",
            confirm=lambda _: pytest.fail("prompted despite conflicting draws"),
        )

    assert _digest(scheduler) == before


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


def test_relabel_option_previews_without_writing_by_default(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    directory, _ = _project(tmp_path, monkeypatch)
    monkeypatch.setattr(sync, "project_database_directory", lambda: directory)
    target = tmp_path / "data" / "databases" / "lottolab.db"
    _insert_target_draws(target, _source())
    source_path = tmp_path / "stage.db"
    _staged(source_path, _source())
    scheduler_path = tmp_path / "Library" / "Application Support" / "LottoLab" / "lottolab.db"
    scheduler_path.parent.mkdir(parents=True)
    _staged(scheduler_path, {})
    monkeypatch.setattr(sync, "_scheduler_database_path", lambda: scheduler_path)
    before_bytes = target.read_bytes()
    before_stat = target.stat()

    assert _run_main(monkeypatch, "--relabel-source", str(source_path)) == 0

    output = capsys.readouterr().out
    assert "BIG_LOTTO: 1 eligible" in output
    assert "DAILY_539: 1 eligible" in output
    assert "POWER_LOTTO: 1 eligible" in output
    assert target.read_bytes() == before_bytes
    assert target.stat().st_size == before_stat.st_size
    assert target.stat().st_mtime_ns == before_stat.st_mtime_ns


def test_build_import_result_keeps_scheduler_source_by_default() -> None:
    draw = _source()[("DAILY_539", "115000002")]
    result = build_import_result(
        {("DAILY_539", "115000002"): draw},
        "DAILY_539",
        [(("DAILY_539", "115000002"), draw)],
    )
    row = result.normalized_rows[0]
    assert row.source_name == "official_scheduler_database"
    assert row.source == "sqlite:official-scheduler/draws/DAILY_539/115000002"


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
    before_snapshot = _logical_snapshot(target)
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
        if answer == "y":
            source_name, source_reference = conn.execute(
                "SELECT source_name, source_reference FROM draws "
                "WHERE lottery_type='DAILY_539' AND draw_number='115000002'"
            ).fetchone()
            assert source_name == "TAIWAN_LOTTERY_OFFICIAL_API"
            assert f"sha256:{_digest(source_path)[:16]}" in source_reference
            assert source_reference.endswith("/draws/DAILY_539/115000002")
    if answer == "n":
        assert _logical_snapshot(target) == before_snapshot
    else:
        backups = list(
            (tmp_path / ".task-data/_scratch/draw-sync/draw-sync-backups").glob("*.sqlite3")
        )
        assert len(backups) == 1 and _logical_snapshot(backups[0]) == before_snapshot


def test_chosen_source_mid_write_failure_restores(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory, target = _project(tmp_path, monkeypatch)
    source_path = tmp_path / "stage.db"
    _staged(source_path, _source())
    source, conflicts = sync.report(source_path, directory)
    assert not conflicts
    before_snapshot = _logical_snapshot(target)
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
    assert _logical_snapshot(target) == before_snapshot
    backups = list((tmp_path / "scratch/draw-sync-backups").glob("*.sqlite3"))
    assert len(backups) == 1 and _logical_snapshot(backups[0]) == before_snapshot


def test_non_official_source_is_rejected_for_writes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _, target = _project(tmp_path, monkeypatch)
    source_path = tmp_path / "other-source.db"
    with sqlite3.connect(source_path) as conn:
        conn.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, draw_date TEXT, "
            "main_numbers_json TEXT, special_numbers_json TEXT)"
        )
        conn.execute(
            "INSERT INTO draws VALUES ('DAILY_539', '115000002', '2026-12-02', '[1,2,3,4,5]', '[]')"
        )
    before = _digest(source_path)
    target_before = _digest(target)
    monkeypatch.setattr(sys.stdin, "isatty", lambda: True)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert _run_main(monkeypatch, "--source", str(source_path), "--execute") == 1
    assert "tools/msa_fetch_official_draws.py" in capsys.readouterr().err
    assert _digest(source_path) == before
    assert _digest(target) == target_before


def _insert_target_draws(target: Path, draws: dict[tuple[str, str], Draw]) -> None:
    repository = SQLiteDrawDataRepository(LocalDataPaths(target.parent, target))
    for game in sync.GAMES:
        game_rows = [(key, draw) for key, draw in draws.items() if key[0] == game]
        if game_rows:
            repository.apply_valid_import(build_import_result(dict(draws), game, game_rows))


def test_relabel_changes_only_eligible_source_fields(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = _target(tmp_path)
    big_lotto = Draw("2026-12-01", (1, 2, 3, 4, 5, 6), (7,))
    daily_539 = Draw("2026-12-02", (1, 2, 3, 4, 5), ())
    power_lotto = Draw("2026-12-03", (1, 2, 3, 4, 5, 6), (7,))
    date_mismatch = Draw("2026-12-04", (2, 3, 4, 5, 6), ())
    other_label = Draw("2026-12-05", (3, 4, 5, 6, 7), ())
    target_draws = {
        ("BIG_LOTTO", "115000001"): big_lotto,
        ("DAILY_539", "115000002"): daily_539,
        ("POWER_LOTTO", "115000003"): power_lotto,
        ("DAILY_539", "115000004"): date_mismatch,
        ("DAILY_539", "115000005"): other_label,
    }
    _insert_target_draws(target, target_draws)
    with sqlite3.connect(target) as conn:
        conn.execute(
            "UPDATE draws SET source_name='TAIWAN_LOTTERY_OFFICIAL_API', "
            "source_reference='already-official' WHERE lottery_type='DAILY_539' "
            "AND draw_number='115000005'"
        )

    source_path = tmp_path / "stage.db"
    staged_draws = {
        **target_draws,
        ("DAILY_539", "115000004"): Draw("2026-12-06", (2, 3, 4, 5, 6), ()),
    }
    _staged(source_path, staged_draws)
    scheduler_path = tmp_path / "scheduler.db"
    _staged(
        scheduler_path,
        {
            ("BIG_LOTTO", "115000001"): big_lotto,
            ("POWER_LOTTO", "115000003"): Draw("2026-12-03", (2, 3, 4, 5, 6, 7), (8,)),
        },
    )
    with sqlite3.connect(target.as_uri() + "?mode=ro", uri=True) as conn:
        columns = [str(row[1]) for row in conn.execute("PRAGMA table_info(draws)")]
        before_rows = {
            (str(row[1]), str(row[2])): tuple(row) for row in conn.execute("SELECT * FROM draws")
        }
    before_snapshot = _logical_snapshot(target)

    changed, backup = sync.relabel_source(
        source_path,
        target,
        scheduler_path,
        tmp_path / "scratch",
        confirm=lambda _prompt: True,
    )

    output = capsys.readouterr().out
    assert "BIG_LOTTO: 0 eligible" in output
    assert "DAILY_539: 1 eligible" in output
    assert "POWER_LOTTO: 1 eligible" in output
    assert changed == 2
    assert backup is not None and _logical_snapshot(backup) == before_snapshot
    with sqlite3.connect(target.as_uri() + "?mode=ro", uri=True) as conn:
        after_rows = {
            (str(row[1]), str(row[2])): tuple(row) for row in conn.execute("SELECT * FROM draws")
        }
    assert set(after_rows) == set(before_rows)
    allowed = {"source_name", "source_reference", "updated_at"}
    indices = {column: columns.index(column) for column in columns}
    eligible = {("DAILY_539", "115000002"), ("POWER_LOTTO", "115000003")}
    for key, before_row in before_rows.items():
        after_row = after_rows[key]
        if key not in eligible:
            assert after_row == before_row
        else:
            for column, index in indices.items():
                if column not in allowed:
                    assert after_row[index] == before_row[index]
            assert after_row[indices["source_name"]] == "TAIWAN_LOTTERY_OFFICIAL_API"
            assert f"sha256:{_digest(source_path)[:16]}" in str(
                after_row[indices["source_reference"]]
            )
            assert after_row[indices["updated_at"]] != before_row[indices["updated_at"]]


def test_relabel_rejects_confirmation_other_than_y(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    target = _target(tmp_path)
    draw = _source()[("DAILY_539", "115000002")]
    _insert_target_draws(target, {("DAILY_539", "115000002"): draw})
    source_path = tmp_path / "stage.db"
    _staged(source_path, _source())
    scheduler_path = tmp_path / "scheduler.db"
    _staged(scheduler_path, {})
    before = _digest(target)
    before_mtime = target.stat().st_mtime_ns

    def uppercase_confirmation(_prompt: str) -> str:
        return "Y"

    monkeypatch.setattr("builtins.input", uppercase_confirmation)

    changed, backup = sync.relabel_source(
        source_path,
        target,
        scheduler_path,
        tmp_path / "scratch",
        confirm=sync.confirm_interactively,
    )

    assert changed == 0
    assert backup is None
    assert _digest(target) == before
    assert target.stat().st_mtime_ns == before_mtime
    assert not (tmp_path / "scratch").exists()
