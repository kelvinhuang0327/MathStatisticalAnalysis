# pyright: reportPrivateUsage=false
from __future__ import annotations

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
import tools.msa_extend_t539_historical as extension
import tools.run_daily539_t539_wave1 as runner

from lottolab.infrastructure.persistence.multiwindow_success_windows_repositories import (
    SQLiteMultiWindowSuccessSourceReader,
)
from lottolab.infrastructure.persistence.t539_historical_repositories import (
    SQLiteT539HistoricalQueryRepository,
    _read_only_connection,
)


def _fixture(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, *, fail: bool = False
) -> tuple[Path, Path, Path]:
    spec = next(
        s
        for s in runner.BIGLOTTO68_TO_T539_CROSS_LOTTERY_R2_STRATEGY_SPECS
        if s.strategy_id == "t539_biglotto_pure_cold_1bet"
    )
    if fail:

        def broken() -> Any:
            raise ValueError("synthetic adapter failure")

        spec = replace(spec, adapter_factory=broken)
    monkeypatch.setattr(runner, "BIGLOTTO68_TO_T539_CROSS_LOTTERY_R2_STRATEGY_SPECS", (spec,))
    monkeypatch.setattr(extension, "SCRATCH", tmp_path)
    historical = tmp_path / "old.sqlite"
    source = tmp_path / "draws.sqlite"
    output = tmp_path / "new.sqlite"
    history = [
        runner.SourceDraw(f"11400000{i}", f"2025-01-0{i}", (1, 2, 3, 4, i + 4)) for i in range(1, 4)
    ]
    with sqlite3.connect(historical) as db:
        runner._init_schema(db)
        runner._ensure_run_metadata(
            db, "old", "schema", "a" * 64, "2025-01-04", "old-commit", (spec,)
        )
        runner._insert_source_draws(db, history)
        runner._ensure_coverage_rows(db, "old", history, (spec,))
        for index in (1, 2):
            runner._target_rows(db, "old", history, spec, "old-commit", "a" * 64, index)
        runner._refresh_coverage(db, "old", (spec,))
        db.execute("UPDATE run_metadata SET status='COMPLETE' WHERE run_id='old'")
    with sqlite3.connect(source) as db:
        db.execute(
            "CREATE TABLE draws (lottery_type TEXT, draw_number TEXT, "
            "draw_date TEXT, main_numbers_json TEXT)"
        )
        rows = [(d.draw_id, d.draw_date, d.numbers) for d in history]
        rows.extend(
            [
                ("114000004", "2025-01-04", (1, 2, 3, 4, 8)),
                ("114000005", "2025-01-05", (1, 2, 3, 4, 9)),
            ]
        )
        db.executemany(
            "INSERT INTO draws VALUES (?, ?, ?, ?)",
            [("DAILY_539", draw, date, json.dumps(numbers)) for draw, date, numbers in rows],
        )
    return historical, source, output


def test_extension_preserves_rows_and_combines_history_for_reader(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    historical, source, output = _fixture(tmp_path, monkeypatch)
    old_digest = extension.sha256_file(historical)
    source_digest = extension.sha256_file(source)
    extension.extend(historical, source, output, runner, extension.VERIFIED_COMMIT)
    assert extension.sha256_file(historical) == old_digest
    assert extension.sha256_file(source) == source_digest
    with sqlite3.connect(historical) as old, sqlite3.connect(output) as new:
        for (table,) in old.execute("SELECT name FROM sqlite_master WHERE type='table'"):
            old_rows = old.execute(f"SELECT * FROM {table}").fetchall()
            new_rows = new.execute(f"SELECT * FROM {table}").fetchall()
            assert all(row in new_rows for row in old_rows)
        run = new.execute("SELECT run_id FROM extension_lineage").fetchone()[0]
        assert (
            new.execute(
                "SELECT COUNT(*) FROM prediction_tickets WHERE run_id=?", (run,)
            ).fetchone()[0]
            == 2
        )
        assert new.execute(
            "SELECT source_sha256, adapter_source_commit FROM run_metadata WHERE run_id=?", (run,)
        ).fetchone() == (source_digest, extension.VERIFIED_COMMIT)
        assert new.execute(
            "SELECT target_draw_id, cutoff_draw_id FROM prediction_tickets "
            "WHERE run_id=? ORDER BY target_draw_date",
            (run,),
        ).fetchall() == [("114000004", "114000003"), ("114000005", "114000004")]
    with _read_only_connection(output) as db:
        assert (
            db.execute("SELECT COUNT(*) FROM prediction_tickets WHERE run_id=?", (run,)).fetchone()[
                0
            ]
            == 4
        )
        assert (
            db.execute(
                "SELECT processed_target_draw_count FROM strategy_coverage WHERE run_id=?", (run,)
            ).fetchone()[0]
            == 4
        )
        assert (
            db.execute(
                "SELECT COUNT(*) FROM prediction_tickets WHERE run_id=?", ("old",)
            ).fetchone()[0]
            == 2
        )
        with pytest.raises(sqlite3.OperationalError):
            db.execute("DELETE FROM main.source_draws")
    bundle = SQLiteMultiWindowSuccessSourceReader(output, "DAILY_539").load_source(run)
    assert bundle is not None
    assert len(bundle.strategies) == 1
    assert len(bundle.strategies[0].observations) == 4
    old_bundle = SQLiteMultiWindowSuccessSourceReader(output, "DAILY_539").load_source("old")
    assert old_bundle is not None
    assert old_bundle.draw_count == 3
    assert len(old_bundle.strategies[0].observations) == 2
    repository = SQLiteT539HistoricalQueryRepository(output)
    runs = repository.list_runs(limit=10, offset=0)
    assert runs.items[0].run_id == run
    assert runs.items[0].draw_count == 5
    assert runs.items[1].draw_count == 3
    assert runs.items[1].last_draw_id == "114000003"
    assert repository.get_draw("old", "114000004") is None
    with pytest.raises(FileExistsError):
        extension.extend(historical, source, output, runner, extension.VERIFIED_COMMIT)


def test_failure_is_recorded(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    historical, source, output = _fixture(tmp_path, monkeypatch, fail=True)
    extension.extend(historical, source, output, runner, extension.VERIFIED_COMMIT)
    with sqlite3.connect(output) as db:
        run = db.execute("SELECT run_id FROM extension_lineage").fetchone()[0]
        assert (
            db.execute("SELECT COUNT(*) FROM failure_ledger WHERE run_id=?", (run,)).fetchone()[0]
            == 2
        )
        assert (
            db.execute("SELECT status FROM run_metadata WHERE run_id=?", (run,)).fetchone()[0]
            == "PARTIAL"
        )
        assert (
            db.execute("SELECT COUNT(*) FROM prediction_scores WHERE run_id=?", (run,)).fetchone()[
                0
            ]
            == 0
        )
    failed = SQLiteT539HistoricalQueryRepository(output).get_target(
        run, "t539_biglotto_pure_cold_1bet:v0.1-t539-batch15:114000004"
    )
    assert failed is not None and failed.target_success is None


def test_target_success_requires_a_winning_ticket(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    historical, source, output = _fixture(tmp_path, monkeypatch)
    extension.extend(historical, source, output, runner, extension.VERIFIED_COMMIT)
    with sqlite3.connect(output) as db:
        run = db.execute("SELECT run_id FROM extension_lineage").fetchone()[0]
        for target, winning in (("114000004", True), ("114000005", False)):
            ticket_json = db.execute(
                "SELECT main_numbers_json FROM prediction_tickets "
                "WHERE run_id=? AND target_draw_id=?",
                (run, target),
            ).fetchone()[0]
            ticket = json.loads(ticket_json)
            actual = ticket if winning else [n for n in range(1, 40) if n not in ticket][:5]
            hits = sorted(set(ticket) & set(actual))
            db.execute(
                "UPDATE source_draws SET main_numbers_json=? WHERE draw_id=?",
                (json.dumps(actual), target),
            )
            db.execute(
                "UPDATE prediction_scores SET actual_main_numbers_json=?, "
                "hit_numbers_json=?, hits=? "
                "WHERE run_id=? AND target_draw_id=?",
                (json.dumps(actual), json.dumps(hits), len(hits), run, target),
            )
            db.execute(
                "UPDATE prediction_tickets SET hits=? WHERE run_id=? AND target_draw_id=?",
                (len(hits), run, target),
            )
    repo = SQLiteT539HistoricalQueryRepository(output)
    for target, expected in (("114000004", True), ("114000005", False)):
        result = repo.get_target(run, f"t539_biglotto_pure_cold_1bet:v0.1-t539-batch15:{target}")
        assert result is not None and result.target_success is expected


def test_rejects_mismatched_overlap_and_gap(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    historical, source, output = _fixture(tmp_path, monkeypatch)
    with sqlite3.connect(source) as db:
        db.execute(
            "UPDATE draws SET main_numbers_json='[1,2,3,4,39]' WHERE draw_number='114000003'"
        )
    with pytest.raises(ValueError, match="overlapping draw mismatch"):
        extension.extend(historical, source, output, runner, extension.VERIFIED_COMMIT)
    assert not output.exists()
    with sqlite3.connect(source) as db:
        db.execute("UPDATE draws SET main_numbers_json='[1,2,3,4,7]' WHERE draw_number='114000003'")
        db.execute("DELETE FROM draws WHERE draw_number='114000004'")
    with pytest.raises(ValueError, match="gap at extension boundary"):
        extension.extend(historical, source, output, runner, extension.VERIFIED_COMMIT)
    assert not output.exists()


def test_numeric_order_handles_year_transition() -> None:
    assert extension.consecutive("99000300", "100000001")
    assert extension.consecutive("115000186", "115000187")
    assert not extension.consecutive("115000186", "115000188")
