from __future__ import annotations

import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import date
from pathlib import Path

import pytest
from tools import msa_replay_source as replay_source

from lottolab.application.holdout.promotion import draw_upper_bound
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.imports.csv_draws import normalized_draw_record_hash
from lottolab.infrastructure.persistence.draw_schema import (
    LocalDataError,
    LocalDataPaths,
    initialize_schema,
)


def _database(directory: Path, draw_ids: tuple[str, ...] = ()) -> Path:
    directory.mkdir(mode=0o700, parents=True)
    path = directory / "lottolab.db"
    initialize_schema(LocalDataPaths(directory, path))
    with sqlite3.connect(path) as connection:
        connection.execute(
            "INSERT INTO ingestion_runs VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            ("run", "TEST", "COMPLETED", "BIG_LOTTO", "source.csv", "0" * 64,
             "test", len(draw_ids), len(draw_ids), 0, 0, 0, draw_ids[0] if draw_ids else None,
             draw_ids[-1] if draw_ids else None, "2026-01-01", "2026-01-01", None),
        )
        for draw_id in draw_ids:
            main = (1, 2, 3, 4, 5, 6)
            special: tuple[int, ...] = ()
            draw_date = date(2026, 1, 1)
            record_hash = normalized_draw_record_hash(
                lottery_type=LotteryType.BIG_LOTTO,
                draw_number=draw_id,
                draw_date_value=draw_date,
                main_numbers=main,
                special_numbers=special,
            )
            connection.execute(
                "INSERT INTO draws (lottery_type,draw_number,draw_date,main_numbers_json,"
                "special_numbers_json,normalized_record_hash,source_name,source_reference,"
                "ingestion_run_id,created_at,updated_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                ("BIG_LOTTO", draw_id, draw_date.isoformat(), json.dumps(main), json.dumps(special),
                 record_hash, "source.csv", "row", "run", "2026-01-01", "2026-01-01"),
            )
    os.chmod(path, 0o600)
    return path


def test_rows_compare_eight_and_nine_digit_draw_ids_numerically(tmp_path: Path) -> None:
    source = _database(tmp_path / "source", ("96000001", "115000011"))
    rows = replay_source.select_scoped_rows(source, "BIG_LOTTO")
    assert len(rows) == 2
    assert [int(row["draw_number"]) for row in rows] == sorted(
        int(row["draw_number"]) for row in rows
    )
    assert int(rows[-1]["draw_number"]) == draw_upper_bound("BIG_LOTTO")


def test_verify_rejects_directory_mode_0755(tmp_path: Path) -> None:
    path = _database(tmp_path / "source")
    os.chmod(path.parent, 0o755)
    with pytest.raises(replay_source.ReplaySourceError, match="directory mode"):
        replay_source.verify(path)


def test_verify_rejects_database_mode_0444(tmp_path: Path) -> None:
    path = _database(tmp_path / "source")
    os.chmod(path, 0o444)
    with pytest.raises(replay_source.ReplaySourceError, match="database mode"):
        replay_source.verify(path)


def test_verify_rejects_wrong_database_filename(tmp_path: Path) -> None:
    path = _database(tmp_path / "source")
    renamed = path.with_name("draws.db")
    path.rename(renamed)
    with pytest.raises(
        replay_source.ReplaySourceError, match=r"filename must be lottolab\.db"
    ):
        replay_source.verify(renamed)


def test_safe_root_rejects_symlinked_parent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _database(tmp_path / "source", ("115000011",))
    scratch = tmp_path / "scratch"
    outside = tmp_path / "outside"
    scratch.mkdir()
    outside.mkdir()
    (scratch / "alias").symlink_to(outside, target_is_directory=True)
    monkeypatch.setattr(replay_source, "SCRATCH", scratch)
    with pytest.raises(replay_source.ReplaySourceError, match="traverse a symbolic link"):
        replay_source.make(source, scratch / "alias" / "source", ("BIG_LOTTO",))


def test_make_rejects_symlink_output_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = _database(tmp_path / "source", ("115000011",))
    scratch = tmp_path / "scratch"
    target = scratch / "target"
    scratch.mkdir()
    target.mkdir()
    (scratch / "alias").symlink_to(target, target_is_directory=True)
    monkeypatch.setattr(replay_source, "SCRATCH", scratch)
    with pytest.raises(
        replay_source.ReplaySourceError, match="output root must not be a symbolic link"
    ):
        replay_source.make(source, scratch / "alias", ("BIG_LOTTO",))


def test_verify_rejects_hard_link(tmp_path: Path) -> None:
    path = _database(tmp_path / "source")
    os.link(path, tmp_path / "alias.db")
    with pytest.raises(replay_source.ReplaySourceError, match="hard links"):
        replay_source.verify(path)


def test_verify_rejects_symbolic_link(tmp_path: Path) -> None:
    path = _database(tmp_path / "source")
    link = tmp_path / "lottolab.db"
    link.symlink_to(path)
    with pytest.raises(replay_source.ReplaySourceError, match="symbolic link"):
        replay_source.verify(link)


def test_verify_rejects_git_worktree_path(tmp_path: Path) -> None:
    directory = tmp_path / "worktree"
    path = _database(directory)
    (directory / ".git").write_text("gitdir: test")
    with pytest.raises(LocalDataError, match="Git worktree"):
        replay_source.verify(path)


def test_verify_rejects_hash_mismatch(tmp_path: Path) -> None:
    path = _database(tmp_path / "source", ("115000011",))
    with sqlite3.connect(path) as connection:
        connection.execute("UPDATE draws SET normalized_record_hash=?", ("f" * 64,))
    with pytest.raises(replay_source.ReplaySourceError, match="hash mismatch"):
        replay_source.verify(path)


def test_verify_rejects_active_sqlite_sidecar(tmp_path: Path) -> None:
    path = _database(tmp_path / "source")
    Path(str(path) + "-journal").write_bytes(b"in progress")
    with pytest.raises(replay_source.ReplaySourceError, match="being written"):
        replay_source.verify(path)


def test_rows_reject_duplicate_ids_from_nonconforming_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = sqlite3.connect(":memory:", isolation_level=None)
    connection.execute("CREATE TABLE draws (lottery_type TEXT, draw_number TEXT)")
    connection.executemany(
        "INSERT INTO draws VALUES (?,?)",
        (("BIG_LOTTO", "96000001"), ("BIG_LOTTO", "96000001")),
    )

    @contextmanager
    def fake_open_database(*_args: object, **_kwargs: object):
        yield connection

    monkeypatch.setattr(replay_source, "open_database", fake_open_database)
    with pytest.raises(replay_source.ReplaySourceError, match="duplicate draw IDs"):
        replay_source.select_scoped_rows(tmp_path / "anything.db", "BIG_LOTTO")


def test_make_reuses_identical_output_and_verify_tracks_the_manifest(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    source = _database(tmp_path / "source", ("96000001", "115000011", "115000012"))
    scratch = tmp_path / "scratch"
    scratch.mkdir()
    monkeypatch.setattr(replay_source, "SCRATCH", scratch)
    root = scratch / "out"
    output = root / "selection" / "lottolab.db"

    assert replay_source.make(source, root, ("BIG_LOTTO",)) == 0
    assert replay_source.make(source, root, ("BIG_LOTTO",)) == 0
    assert "verified existing source: rows=2 " in capsys.readouterr().out
    replay_source.verify(output)
    assert "rows=2 max_draw=115000011 post_endpoint=0" in capsys.readouterr().out
    replay_source.verify(source)
    assert "post_endpoint=UNKNOWN" in capsys.readouterr().out

    changed = _database(tmp_path / "changed", ("115000011",))
    before = output.read_bytes()
    with pytest.raises(replay_source.ReplaySourceError, match="refusing overwrite"):
        replay_source.make(changed, root, ("BIG_LOTTO",))
    assert output.read_bytes() == before

    with sqlite3.connect(output) as connection:
        connection.execute("UPDATE draws SET source_reference='edited'")
    with pytest.raises(replay_source.ReplaySourceError, match="changed since make"):
        replay_source.verify(output)


def test_cli_reports_incompatible_schema_without_a_traceback(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    path = _database(tmp_path / "source")
    with sqlite3.connect(path) as connection:
        connection.execute("DROP INDEX idx_draws_history")
    assert replay_source.main(["verify", str(path)]) == 2
    assert capsys.readouterr().err.startswith("error: database schema")
