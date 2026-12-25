# pyright: reportPrivateUsage=false
from __future__ import annotations

import json
import sqlite3
import sys
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import Mock

import pytest
import tools.msa_extend_t539_historical as extension
import tools.run_daily539_t539_wave1 as runner
from tools import msa_scratch_clone_guard as guard

from lottolab.application.holdout import promotion
from lottolab.infrastructure.persistence.multiwindow_success_windows_repositories import (
    SQLiteMultiWindowSuccessSourceReader,
)
from lottolab.infrastructure.persistence.t539_historical_repositories import (
    SQLiteT539HistoricalQueryRepository,
    _read_only_connection,
)


@pytest.fixture(autouse=True)
def selection_end(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        promotion, "load_boundaries", lambda: {"DAILY_539": {"selection_end": "114000005"}}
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
    monkeypatch.setattr(extension, "assert_clone_headroom", Mock())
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


def test_extension_rejects_insufficient_space_before_output_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    historical, source, output = _fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(extension, "assert_clone_headroom", guard.assert_clone_headroom)
    monkeypatch.setattr(guard.shutil, "disk_usage", Mock(return_value=SimpleNamespace(free=0)))

    with pytest.raises(guard.InsufficientScratchSpaceError):
        extension.extend(historical, source, output, runner, extension.VERIFIED_COMMIT)

    assert not output.exists()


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


def test_multiwindow_reader_caps_crossing_and_all_future_targets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    historical, source, output = _fixture(tmp_path, monkeypatch)
    extension.extend(historical, source, output, runner, extension.VERIFIED_COMMIT)
    with sqlite3.connect(output) as db:
        run = db.execute("SELECT run_id FROM extension_lineage").fetchone()[0]

    boundaries = tmp_path / "boundaries.json"
    boundaries.write_text(
        json.dumps(
            {
                "BIG_LOTTO": {"selection_end": "115000011"},
                "DAILY_539": {"selection_end": "114000004"},
                "POWER_LOTTO": {"selection_end": "114000065"},
            }
        ),
        encoding="utf-8",
    )
    crossing = SQLiteMultiWindowSuccessSourceReader(
        output, "DAILY_539", selection_ends_path=boundaries
    ).load_source(run)
    assert crossing is not None
    assert [item.target_id for item in crossing.strategies[0].observations] == [
        "114000002",
        "114000003",
        "114000004",
    ]

    boundaries.write_text(
        json.dumps(
            {
                "BIG_LOTTO": {"selection_end": "115000011"},
                "DAILY_539": {"selection_end": "114000005"},
                "POWER_LOTTO": {"selection_end": "114000065"},
            }
        ),
        encoding="utf-8",
    )
    entirely_before = SQLiteMultiWindowSuccessSourceReader(
        output, "DAILY_539", selection_ends_path=boundaries
    ).load_source(run)
    assert entirely_before is not None
    assert [item.target_id for item in entirely_before.strategies[0].observations] == [
        "114000002",
        "114000003",
        "114000004",
        "114000005",
    ]

    boundaries.write_text(
        json.dumps(
            {
                "BIG_LOTTO": {"selection_end": "115000011"},
                "DAILY_539": {"selection_end": "114000001"},
                "POWER_LOTTO": {"selection_end": "114000065"},
            }
        ),
        encoding="utf-8",
    )
    entirely_future = SQLiteMultiWindowSuccessSourceReader(
        output, "DAILY_539", selection_ends_path=boundaries
    ).load_source(run)
    assert entirely_future is not None
    assert entirely_future.strategies[0].observations == ()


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


def test_selection_sql_filters_before_reading_draw_contents(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        promotion, "load_boundaries", lambda: {"DAILY_539": {"selection_end": "100000001"}}
    )
    old = sqlite3.connect(":memory:")
    old.executescript("""
        CREATE TABLE source_draws(draw_id, draw_date, main_numbers_json);
        INSERT INTO source_draws VALUES ('99000300','2010-12-31','[1,2,3,4,5]');
    """)
    source = sqlite3.connect(":memory:")
    source.executescript("""
        CREATE TABLE raw(lottery_type,draw_number,draw_date,numbers);
        CREATE VIEW draws AS SELECT lottery_type,draw_number,draw_date,
            payload(numbers) AS main_numbers_json FROM raw;
        INSERT INTO raw VALUES ('DAILY_539','100000001','2011-01-01','[1,2,3,4,6]');
        INSERT INTO raw VALUES ('DAILY_539','99000300','2010-12-31','[1,2,3,4,5]');
    """)
    seen: list[str] = []

    def payload(value: str) -> str:
        seen.append(value)
        return value

    source.create_function("payload", 1, payload)
    # First reserved, first deferred, future, and malformed SQLite CAST inputs.
    excluded = (
        "100000002",
        "100000102",
        "101000001",
        None,
        "",
        "text",
        "1",
        "9900030x",
        "99000300\x00x",
        " 99000300",
        "99000300 ",
        "+99000300",
        "1.00e008",
        "\uff19" * 8,
        b"99000300",
    )
    source.executemany(
        "INSERT INTO raw VALUES ('DAILY_539',?,'2011-01-02','broken')",
        [(value,) for value in excluded],
    )
    history, added = extension.source_extension(old, source)
    assert history == [("99000300", "2010-12-31", "[1,2,3,4,5]")]
    assert added == [("100000001", "2011-01-01", "[1,2,3,4,6]")]
    assert "broken" not in seen


@pytest.mark.parametrize("invalid", ["114000006", None, "11400000X", "11400001\x00", ""])
def test_invalid_history_rejected_before_any_payload(invalid: str | None) -> None:
    old = sqlite3.connect(":memory:")
    old.execute("CREATE TABLE source_draws(draw_id,draw_date,main_numbers_json)")
    old.executemany(
        "INSERT INTO source_draws VALUES (?, '2025-01-01', 'broken')",
        [("114000001",), (invalid,)],
    )
    statements: list[str] = []
    old.set_trace_callback(statements.append)
    with pytest.raises(ValueError, match="experiment"):
        extension.source_extension(old, sqlite3.connect(":memory:"))
    assert statements and all("main_numbers_json" not in sql.lower() for sql in statements)


@pytest.mark.parametrize(
    ("end", "error"),
    [("114000002", "experiment"), ("114000003", "no new draws"), (None, "selection_end")],
)
def test_no_output_for_ineligible_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, end: str | None, error: str
) -> None:
    historical, source, output = _fixture(tmp_path, monkeypatch)
    bound = Mock(return_value=int(end) if end else None)
    monkeypatch.setattr(promotion, "draw_upper_bound", bound)
    before = extension.sha256_file(historical)
    with pytest.raises(ValueError, match=error):
        extension.extend(historical, source, output, runner, extension.VERIFIED_COMMIT)
    bound.assert_called_once_with("DAILY_539", promotion.DrawReadMode.EXPERIMENT)
    assert not output.exists()
    assert extension.sha256_file(historical) == before


def test_research_rejects_archived_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(promotion, "ROOT", tmp_path)
    with pytest.raises(ValueError, match="current worktree"):
        extension.source_extension(sqlite3.connect(":memory:"), sqlite3.connect(":memory:"))


def test_duplicate_new_draw_is_not_silently_collapsed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    historical, source, output = _fixture(tmp_path, monkeypatch)
    with sqlite3.connect(source) as source_db:
        source_db.execute(
            "INSERT INTO draws VALUES ('DAILY_539','114000004','2025-01-04','[1,2,3,4,30]')"
        )
    with pytest.raises(ValueError, match=r"duplicate|gap"):
        extension.extend(historical, source, output, runner, extension.VERIFIED_COMMIT)
    assert not output.exists()


def test_verified_historical_cli_keeps_full_archive(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    historical, source, output = _fixture(tmp_path, monkeypatch)
    monkeypatch.setattr(
        promotion, "load_boundaries", lambda: {"DAILY_539": {"selection_end": "114000004"}}
    )
    with extension.readonly(historical) as old, extension.readonly(source) as new:
        assert [r[0] for r in extension.source_extension(old, new)[1]] == ["114000004"]
    monkeypatch.setattr(extension, "verify_producer", Mock(return_value=extension.VERIFIED_COMMIT))
    monkeypatch.setattr(extension, "load_producer", Mock(return_value=runner))
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "t539",
            "--historical",
            str(historical),
            "--draws",
            str(source),
            "--producer",
            str(tmp_path),
            "--commit",
            extension.VERIFIED_COMMIT,
            "--output",
            str(output),
        ],
    )
    extension.main()
    with extension.readonly(output) as db:
        assert db.execute(
            "SELECT draw_id FROM source_draws ORDER BY draw_order DESC LIMIT 2"
        ).fetchall() == [("114000005",), ("114000004",)]
