from __future__ import annotations

import json
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar
from unittest.mock import Mock

import pytest
from tools import msa_extend_p638_replay as extension
from tools import msa_scratch_clone_guard as guard

from lottolab.application.holdout import promotion
from lottolab.research import powerlotto_wave1
from lottolab.strategies.adapters.base import SourceNativePortfolioClosure


@dataclass(frozen=True)
class Draw:
    draw_number: str
    draw_date: str
    main_numbers: tuple[int, ...]
    second_number: int
    source_reference: str = "test"


def test_copy_replay_gates_space_before_creating_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source, output = tmp_path / "source.sqlite3", tmp_path / "output.sqlite3"
    with sqlite3.connect(source) as db:
        db.execute("CREATE TABLE example (value INTEGER)")
        db.execute("INSERT INTO example VALUES (42)")
    monkeypatch.setattr(guard.shutil, "disk_usage", Mock(return_value=SimpleNamespace(free=0)))
    with pytest.raises(guard.InsufficientScratchSpaceError):
        extension.copy_replay(source, output)
    assert not output.exists()
    monkeypatch.setattr(
        guard.shutil, "disk_usage", Mock(return_value=SimpleNamespace(free=20 * 1024**3))
    )
    extension.copy_replay(source, output)
    with sqlite3.connect(output) as db:
        assert db.execute("SELECT value FROM example").fetchone() == (42,)


class Wave:
    LOTTERY_TYPE = "POWER_LOTTO"
    TARGET_STATUS_EXCLUDED_SOURCE_NATIVE_PORTFOLIO_CLOSURE = (
        "EXCLUDED_SOURCE_NATIVE_PORTFOLIO_CLOSURE"
    )
    PowerLottoDrawRecord = Draw
    histories: ClassVar[list[tuple[str, ...]]] = []

    @staticmethod
    def normalize_draws(draws: Any) -> tuple[Draw, ...]:
        return tuple(sorted(draws, key=lambda d: (d.draw_date, int(d.draw_number))))

    @staticmethod
    def _history_payload(draws: tuple[Draw, ...]) -> tuple[Draw, ...]:
        return draws

    @classmethod
    def _invoke_strategy(cls, strategy: Any, history: tuple[Draw, ...]) -> Any:
        cls.histories.append(tuple(d.draw_number for d in history))
        if strategy.strategy_id == "bad":
            raise RuntimeError("prediction failed")
        if strategy.strategy_id == "closure":
            raise SourceNativePortfolioClosure(
                strategy_id="closure", expected_ticket_count=1, actual_ticket_count=0
            )
        return (((1, 2, 3, 4, 5, 6), 2),)

    @staticmethod
    def _import_ssot() -> tuple[str, str, int, Any]:
        def predict(_history: list[Draw]) -> int:
            return 2

        return "v1", "test", 0, predict


@pytest.fixture(autouse=True)
def selection_end(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        promotion, "load_boundaries", lambda: {"POWER_LOTTO": {"selection_end": "100000003"}}
    )


def _source() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE draws(lottery_type,draw_number,draw_date,main_numbers_json,"
        "special_numbers_json,source_reference)"
    )
    return db


def _replay() -> sqlite3.Connection:
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE draws(run_id,draw_number,draw_date,main_numbers_json,
            second_number,source_reference);
        INSERT INTO draws VALUES ('old','99000104','2010-12-31','[1,2,3,4,5,6]',2,'s');
        INSERT INTO draws VALUES ('other','100000004','2011-01-04','broken',9,'s');
    """)
    return db


def test_draw_reconciliation_rejects_changed_overlap_and_orders_new() -> None:
    db = _source()
    old = (Draw("100000001", "2026-01-01", (1, 2, 3, 4, 5, 6), 2),)
    rows = [
        ("POWER_LOTTO", "100000003", "2026-01-03", json.dumps([2, 3, 4, 5, 6, 7]), "[3]", "s"),
        ("POWER_LOTTO", "100000001", "2026-01-01", json.dumps([1, 2, 3, 4, 5, 6]), "[2]", "s"),
        ("POWER_LOTTO", "100000002", "2026-01-02", json.dumps([1, 2, 3, 4, 5, 7]), "[1]", "s"),
    ]
    db.executemany("INSERT INTO draws VALUES (?,?,?,?,?,?)", rows)
    result, count = extension.extend_draws(old, db, Wave)
    assert count == 2
    assert [d.draw_number for d in result] == ["100000001", "100000002", "100000003"]
    db.execute("UPDATE draws SET special_numbers_json='[8]' WHERE draw_number='100000001'")
    with pytest.raises(ValueError, match="overlapping draw differs"):
        extension.extend_draws(old, db, Wave)


def test_only_visible_draws_reach_python_across_years() -> None:
    old = extension.read_draws(_replay(), "old", powerlotto_wave1)
    db = _source()
    db.executemany(
        "INSERT INTO draws VALUES ('POWER_LOTTO',?,?,'[1,2,3,4,5,6]',?,'s')",
        [(100000000 + i, f"2011-01-0{i}", f"[{i + 5}]") for i in (3, 1, 2)],
    )
    # Both number columns must be filtered in SQL, even before sqlite3 decodes text.
    excluded = (
        "100000004",
        "100000104",
        "101000001",
        None,
        "",
        "text",
        "1",
        "9900010x",
        "99000104\x00x",
        " 99000104",
        "99000104 ",
        "+99000104",
        "1.00e008",
        "\uff19" * 8,
        b"99000104",
    )
    db.executemany(
        "INSERT INTO draws VALUES ('POWER_LOTTO',?,'2011-01-04','broken','broken',"
        "CAST(X'80' AS TEXT))",
        [(value,) for value in excluded],
    )
    result, count = extension.extend_draws(old, db, powerlotto_wave1)
    assert count == 3
    assert [(row.draw_number, row.second_number) for row in result] == [
        ("99000104", 2),
        ("100000001", 6),
        ("100000002", 7),
        ("100000003", 8),
    ]


@pytest.mark.parametrize("invalid", ["100000004", None, "9900010x", "99000104\x00", ""])
def test_rejects_ineligible_replay_before_reading_either_zone(invalid: str | None) -> None:
    db = _replay()
    db.execute("INSERT INTO draws VALUES ('old',?,'2011-01-04','broken',9,'s')", (invalid,))
    statements: list[str] = []
    db.set_trace_callback(statements.append)
    with pytest.raises(ValueError, match="experiment"):
        extension.read_draws(db, "old", powerlotto_wave1)
    assert statements and all(
        "main_numbers_json" not in sql.lower() and "second_number" not in sql.lower()
        for sql in statements
    )


def test_direct_extension_rejects_out_of_bounds_history() -> None:
    old = (Draw("100000004", "2011-01-04", (1, 2, 3, 4, 5, 6), 2),)
    with pytest.raises(ValueError, match="experiment"):
        extension.extend_draws(old, sqlite3.connect(":memory:"), Wave)


def test_research_rejects_archived_policy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(promotion, "ROOT", tmp_path)
    with pytest.raises(ValueError, match="current worktree"):
        extension.read_draws(_replay(), "old", Wave)


def test_missing_bound_rejected_by_both_readers(monkeypatch: pytest.MonkeyPatch) -> None:
    old = extension.read_draws(_replay(), "old", Wave)
    bound = Mock(return_value=None)
    monkeypatch.setattr(promotion, "draw_upper_bound", bound)
    with pytest.raises(ValueError, match="selection_end"):
        extension.read_draws(_replay(), "old", Wave)
    with pytest.raises(ValueError, match="selection_end"):
        extension.extend_draws(old, _source(), Wave)
    assert bound.call_count == 2
    bound.assert_called_with("POWER_LOTTO", promotion.DrawReadMode.EXPERIMENT)


@pytest.mark.parametrize("special", ["[]", "[1,2]", "[0]", "[9]", "[true]", "[2.5]", '["2"]'])
def test_invalid_second_zone_is_rejected(special: str) -> None:
    db = _source()
    db.execute(
        "INSERT INTO draws VALUES ('POWER_LOTTO','100000001','2011-01-01','[1,2,3,4,5,6]',?,'s')",
        (special,),
    )
    with pytest.raises(ValueError, match="second"):
        extension.extend_draws(extension.read_draws(_replay(), "old", Wave), db, powerlotto_wave1)


@pytest.mark.parametrize(
    ("periods", "error"),
    [((2,), "gap"), ((1, 3), "gap"), ((1, 1), "duplicate"), ((4,), "no new draws")],
)
def test_no_partial_result_on_invalid_or_empty_append(periods: tuple[int, ...], error: str) -> None:
    db = _source()
    db.executemany(
        "INSERT INTO draws VALUES ('POWER_LOTTO',?,?,'[1,2,3,4,5,6]',?,'s')",
        [(f"10000000{i}", f"2011-01-0{i}", f"[{pos}]") for pos, i in enumerate(periods, 1)],
    )
    old = extension.read_draws(_replay(), "old", Wave)
    with pytest.raises(ValueError, match=error):
        extension.extend_draws(old, db, Wave)
    assert db.execute("SELECT COUNT(*) FROM draws").fetchone() == (len(periods),)


@pytest.mark.parametrize("has_new", [False, True])
def test_verified_cli_reconstructs_standard_history_before_writing_outputs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, has_new: bool
) -> None:
    # Both the verified parent and its extension are past the synthetic research limit.
    with sqlite3.connect(tmp_path / "ranking") as db:
        db.executescript("""
            CREATE TABLE p638_current_run(run_id,completed_at);
            INSERT INTO p638_current_run VALUES ('old','2011-01-04');
        """)
    with sqlite3.connect(tmp_path / "replay") as db:
        db.executescript("""
            CREATE TABLE draws(run_id,draw_number,draw_date,main_numbers_json,
                second_number,source_reference);
            INSERT INTO draws VALUES ('old','100000004','2011-01-04','[1,2,3,4,5,6]',2,'s');
        """)
    with sqlite3.connect(tmp_path / "draw-db") as db:
        _source().backup(db)
        if has_new:
            db.execute(
                "INSERT INTO draws VALUES ('POWER_LOTTO','100000005','2011-01-05',"
                "'[1,2,3,4,5,6]','[8]','s')"
            )
    outputs = ("output-replay", "output-ranking", "verification-ranking")
    argv = ["p638", "--commit", "test"]
    for name in ("replay", "ranking", "draw-db", "producer", *outputs):
        argv.extend([f"--{name}", str(tmp_path / name)])
    monkeypatch.setattr(sys, "argv", argv)
    monkeypatch.setattr(sys, "path", sys.path.copy())
    monkeypatch.setattr(extension, "SCRATCH_ROOT", tmp_path)
    monkeypatch.setattr(extension, "verify_producer", Mock(return_value="test"))
    producer = SimpleNamespace(__file__=str(tmp_path / "producer/src/lottolab/__init__.py"))
    modules = Mock(side_effect=[Wave, SimpleNamespace(), producer])
    monkeypatch.setattr(extension, "importlib", SimpleNamespace(import_module=modules))
    monkeypatch.setattr(extension, "selected", Mock(return_value=()))
    monkeypatch.setattr(extension, "verify_sample", Mock())
    # Stop after reconciliation. No archived producer or ranking write is needed.
    projection = Mock(side_effect=RuntimeError("reached projection"))
    monkeypatch.setattr(extension, "verify_projection", projection)
    if has_new:
        with pytest.raises(RuntimeError, match="reached projection"):
            extension.main()
        projection.assert_called_once()
    else:
        with pytest.raises(ValueError, match="no new draws"):
            extension.main()
        projection.assert_not_called()
    assert all(not (tmp_path / name).exists() for name in outputs)


def test_new_targets_use_only_previous_history_and_record_failure() -> None:
    db = sqlite3.connect(":memory:")
    db.executescript("""
        CREATE TABLE draws(run_id,draw_number,draw_date,main_numbers_json,
            second_number,source_reference);
        CREATE TABLE strategy_targets(run_id,strategy_id,strategy_version,lottery_type,
            target_draw_number,cutoff_draw_number,cutoff_index,expected_ticket_count,
            status,failure_reason);
        CREATE TABLE tickets(run_id,strategy_id,strategy_version,lottery_type,target_draw_number,
            ticket_position,predicted_main_numbers_json,predicted_second_number,
            native_ticket_count,status,ssot_version,provenance);
        CREATE TABLE scores(run_id,strategy_id,strategy_version,lottery_type,target_draw_number,
            ticket_position,zone1_hits,zone2_hit);
        CREATE TABLE failures(run_id,strategy_id,strategy_version,lottery_type,target_draw_number,
            status,failure_reason);
    """)
    draws = (
        Draw("1", "2026-01-01", (1, 2, 3, 4, 5, 6), 1),
        Draw("2", "2026-01-02", (1, 2, 3, 7, 8, 9), 2),
        Draw("3", "2026-01-03", (4, 5, 6, 7, 8, 9), 1),
    )
    strategies = tuple(
        SimpleNamespace(
            strategy_id=name,
            strategy_version="v1",
            min_history=1,
            native_ticket_count=1,
            provenance="test",
        )
        for name in ("good", "bad", "closure")
    )
    Wave.histories = []
    assert extension.add_targets(db, "new", draws, 1, strategies, Wave) == 2
    assert Wave.histories == [("1",), ("1",), ("1",), ("1", "2"), ("1", "2"), ("1", "2")]
    assert db.execute(
        "SELECT target_draw_number,cutoff_draw_number,status FROM strategy_targets "
        "WHERE strategy_id='good' ORDER BY target_draw_number"
    ).fetchall() == [("2", "1", "COMPLETE"), ("3", "2", "COMPLETE")]
    assert db.execute(
        "SELECT target_draw_number,zone1_hits,zone2_hit FROM scores ORDER BY target_draw_number"
    ).fetchall() == [("2", 3, 1), ("3", 3, 0)]
    assert db.execute(
        "SELECT count(*) FROM failures WHERE status='FAILED' "
        "AND failure_reason LIKE '%prediction failed%'"
    ).fetchone() == (2,)
    assert db.execute(
        "SELECT count(*) FROM failures WHERE status='EXCLUDED_SOURCE_NATIVE_PORTFOLIO_CLOSURE' "
        "AND failure_reason LIKE '%emitted 0 of 1%'"
    ).fetchone() == (2,)


def test_current_reader_orders_draw_boundaries_by_date_and_integer(tmp_path: Path) -> None:
    from lottolab.infrastructure.persistence.p638_base_data_repositories import (
        SQLiteP638BaseDataQueryRepository,
    )
    from lottolab.infrastructure.persistence.p638_current_ranking_schema import initialize_schema

    path = tmp_path / "ranking.sqlite3"
    initialize_schema(path)
    with sqlite3.connect(path) as db:
        db.execute(
            "INSERT INTO p638_current_run VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                "run",
                "P638_HISTORICAL_RESULTS_CURRENT_PRIZE_RANKING_V1",
                "POWER_LOTTO",
                "a" * 64,
                "b" * 64,
                "c" * 64,
                5,
                "97000001",
                "115000098",
                1,
                0,
                0,
                "prize",
                "source",
                "2026-01-01",
                "2026-01-01",
            ),
        )
        db.execute(
            "INSERT INTO p638_current_strategy VALUES (?,?,?,?,?,?,?)",
            ("run", "strategy", "v1", 1, 0, "[]", "test"),
        )
        for number, date in (
            ("97000001", "2008-01-24"),
            ("97000002", "2008-01-24"),
            ("100000001", "2011-01-01"),
            ("115000097", "2026-12-07"),
            ("115000098", "2026-12-07"),
        ):
            db.execute(
                "INSERT INTO p638_current_target VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    number,
                    "run",
                    "strategy",
                    "v1",
                    number,
                    date,
                    None,
                    0,
                    1,
                    "EXCLUDED_INSUFFICIENT_HISTORY",
                    None,
                ),
            )
    # The synthetic draws run past the real selection end; this test is about ordering.
    ends = tmp_path / "boundaries.json"
    ends.write_text(
        json.dumps(
            {
                lottery: {"selection_end": "115000098"}
                for lottery in ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
            }
        ),
        encoding="utf-8",
    )
    repo = SQLiteP638BaseDataQueryRepository(path, selection_ends_path=ends)
    metrics = repo.get_metrics("run", strategy_id="strategy")
    strategies = repo.list_strategies("run", limit=10, offset=0)
    assert metrics is not None and strategies is not None
    for item in (metrics, strategies.items[0]):
        assert (item.first_draw_number, item.first_draw_date) == ("97000001", "2008-01-24")
        assert (item.last_draw_number, item.last_draw_date) == ("115000098", "2026-12-07")
    empty = repo.get_metrics("run", strategy_id="missing")
    assert empty is not None and empty.first_draw_number is None and empty.last_draw_number is None
