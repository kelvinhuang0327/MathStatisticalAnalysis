from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import pytest
from tools import msa_extend_p638_replay as extension

from lottolab.strategies.adapters.base import SourceNativePortfolioClosure


@dataclass(frozen=True)
class Draw:
    draw_number: str
    draw_date: str
    main_numbers: tuple[int, ...]
    second_number: int
    source_reference: str = "test"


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


def test_draw_reconciliation_rejects_changed_overlap_and_orders_new() -> None:
    db = sqlite3.connect(":memory:")
    db.execute(
        "CREATE TABLE draws(lottery_type,draw_number,draw_date,main_numbers_json,"
        "special_numbers_json,source_reference)"
    )
    old = (Draw("1", "2026-01-01", (1, 2, 3, 4, 5, 6), 2),)
    rows = [
        ("POWER_LOTTO", "3", "2026-01-03", json.dumps([2, 3, 4, 5, 6, 7]), "[3]", "s"),
        ("POWER_LOTTO", "1", "2026-01-01", json.dumps([1, 2, 3, 4, 5, 6]), "[2]", "s"),
        ("POWER_LOTTO", "2", "2026-01-02", json.dumps([1, 2, 3, 4, 5, 7]), "[1]", "s"),
    ]
    db.executemany("INSERT INTO draws VALUES (?,?,?,?,?,?)", rows)
    result, count = extension.extend_draws(old, db, Wave)
    assert count == 2
    assert [d.draw_number for d in result] == ["1", "2", "3"]
    db.execute("UPDATE draws SET special_numbers_json='[8]' WHERE draw_number='1'")
    with pytest.raises(ValueError, match="overlapping draw differs"):
        extension.extend_draws(old, db, Wave)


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
    repo = SQLiteP638BaseDataQueryRepository(path)
    metrics = repo.get_metrics("run", strategy_id="strategy")
    strategies = repo.list_strategies("run", limit=10, offset=0)
    assert metrics is not None and strategies is not None
    for item in (metrics, strategies.items[0]):
        assert (item.first_draw_number, item.first_draw_date) == ("97000001", "2008-01-24")
        assert (item.last_draw_number, item.last_draw_date) == ("115000098", "2026-12-07")
    empty = repo.get_metrics("run", strategy_id="missing")
    assert empty is not None and empty.first_draw_number is None and empty.last_draw_number is None
