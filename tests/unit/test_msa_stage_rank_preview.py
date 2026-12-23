from __future__ import annotations

import json
import sqlite3
from datetime import date, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any

from tools import msa_stage_rank_preview as preview

from lottolab.application.replay_official_ranking import BigLottoExpectations
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)

LOTTERY_DATA: dict[str, tuple[list[int], list[int], list[int], int | None]] = {
    "BIG_LOTTO": ([1, 2, 3, 4, 5, 6], [1, 2, 3, 4, 5, 6], [7], None),
    "DAILY_539": ([1, 2, 3, 4, 5], [1, 2, 3, 4, 5], [], None),
    "POWER_LOTTO": ([1, 2, 3, 4, 5, 6], [1, 2, 3, 4, 5, 6], [1], 1),
}


def _create_stage(path: Path) -> None:
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema(version,checksum) VALUES (?,?)",
            (SCHEMA_VERSION, SCHEMA_CHECKSUM),
        )


def _add_run(
    connection: sqlite3.Connection,
    *,
    run_id: str,
    lottery: str,
    strategy_id: str,
    draw_ids: list[str],
    statuses: dict[str, str | None],
    execution_version: str = "execution-v1",
) -> None:
    main, ticket_main, special, ticket_special = LOTTERY_DATA[lottery]
    rule_boundary = "103000081" if lottery == "BIG_LOTTO" else "114000001"
    targets: list[dict[str, Any]] = []
    for index, draw_id in enumerate(draw_ids):
        targets.append(
            {
                "draw_number": draw_id,
                "draw_date": (date(2026, 1, 1) + timedelta(days=index)).isoformat(),
                "main_numbers": main,
                "special_numbers": special,
                "source_identity": f"source-{run_id}",
            }
        )
    manifest = {
        "lottery_type": lottery,
        "execution_version": execution_version,
        "dataset_identity": "dataset-v1",
        "rule": "RULE_N",
        "rule_boundary_exclusive": rule_boundary,
        "scorer_sha256": "a" * 64,
        "prize_rule_version": "synthetic-v1",
        "strategies": [
            {"strategy_id": strategy_id, "strategy_version": "v1", "strategy_name": strategy_id}
        ],
        "target_draw_ids": draw_ids,
        "targets": targets,
        "expected_cells": len(draw_ids),
    }
    connection.execute(
        "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) VALUES (?,?,?)",
        (run_id, json.dumps(manifest), len(draw_ids)),
    )
    connection.execute(
        "INSERT INTO replay_backfill_strategy_inventory VALUES (?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            run_id,
            lottery,
            strategy_id,
            "v1",
            strategy_id,
            "ACTIVE",
            "READY",
            "synthetic",
            1,
            len(draw_ids),
            "READY",
            "inventory-source",
        ),
    )
    for target in targets:
        draw_id = target["draw_number"]
        connection.execute(
            "INSERT INTO replay_backfill_targets VALUES (?,?,?,?,?,?,?)",
            (
                run_id,
                lottery,
                draw_id,
                target["draw_date"],
                json.dumps(main),
                json.dumps(special),
                f"source-{run_id}",
            ),
        )
        status = statuses.get(draw_id)
        if status is None:
            continue
        cell_id = f"{run_id}:{strategy_id}:{draw_id}"
        payload: dict[str, Any] = {"source_history_provenance_status": "VERIFIED"}
        if status == "COMPLETE":
            predicted: dict[str, Any] = {"ticket_position": 1, "main_numbers": ticket_main}
            if lottery == "POWER_LOTTO" and ticket_special is not None:
                predicted["special_number"] = ticket_special
            else:
                predicted["special_number"] = None
            winning: dict[str, Any] = {"main_numbers": main}
            if lottery in ("BIG_LOTTO", "POWER_LOTTO"):
                winning["special_number"] = special[0]
            else:
                winning["special_number"] = None
            payload.update(
                {
                    "expected_native_ticket_count": 1,
                    "predicted_tickets": [predicted],
                    "winning_numbers": winning,
                }
            )
        connection.execute(
            "INSERT INTO replay_backfill_cells(cell_identity,lottery_type,strategy_id,"
            "strategy_version,execution_version,dataset_identity,target_draw_id,target_draw_date,"
            "execution_status,result_identity,payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                cell_id,
                lottery,
                strategy_id,
                "v1",
                execution_version,
                "dataset-v1",
                draw_id,
                target["draw_date"],
                status,
                f"result-{cell_id}",
                json.dumps(payload),
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_run_cells VALUES (?,?)", (run_id, cell_id)
        )
        if status == "COMPLETE":
            connection.execute(
                "INSERT INTO replay_backfill_tickets VALUES (?,?,?,?,?,?,?)",
                (
                    cell_id,
                    1,
                    json.dumps(ticket_main),
                    json.dumps([] if ticket_special is None else [ticket_special]),
                    None,
                    None,
                    None,
                ),
            )


def _draw_ids(start: int, count: int) -> list[str]:
    return [f"114{start + index:06d}" for index in range(count)]


def test_complete_stage_reports_rank_for_all_lotteries_and_safe_json(
    tmp_path: Path, capsys: Any
) -> None:
    database = tmp_path / "complete.sqlite3"
    _create_stage(database)
    with sqlite3.connect(database) as connection:
        for index, lottery in enumerate(LOTTERY_DATA):
            draw_id = "114000050" if lottery == "POWER_LOTTO" else _draw_ids(100 + index, 1)[0]
            _add_run(
                connection,
                run_id=f"run-{lottery}",
                lottery=lottery,
                strategy_id=f"strategy-{lottery}",
                draw_ids=[draw_id],
                statuses={draw_id: "COMPLETE"},
            )
    assert preview.main([str(database), "--json", "--expect-full-ranked", "3"]) == 0
    output = capsys.readouterr().out
    payload = json.loads(output)
    assert payload["summary"] == "會有 FULL 名次 3/3"
    assert payload["assertion_passed"] is True
    assert all(
        strategy["windows"]["FULL"]["has_rank"] is True
        for lottery in payload["databases"][0]["lotteries"]
        for strategy in lottery["strategies"]
    )
    for forbidden in ("期望", "增益", "命中", "開獎號碼", "票面", "ticket", "winning_numbers"):
        assert forbidden not in output
    assert preview.main([str(database), "--expect-full-ranked", "2"]) == 1
    capsys.readouterr()


def test_opening_warmup_middle_gap_and_failed_cell_are_distinguished(tmp_path: Path) -> None:
    database = tmp_path / "gaps.sqlite3"
    _create_stage(database)
    draws = _draw_ids(200, 4)
    with sqlite3.connect(database) as connection:
        _add_run(
            connection,
            run_id="warmup",
            lottery="BIG_LOTTO",
            strategy_id="warmup-only",
            draw_ids=draws,
            statuses={draws[0]: "NOT_ELIGIBLE", **{draw: "COMPLETE" for draw in draws[1:]}},
        )
        _add_run(
            connection,
            run_id="middle",
            lottery="BIG_LOTTO",
            strategy_id="middle-gap",
            draw_ids=draws,
            statuses={
                draws[0]: "COMPLETE",
                draws[1]: "COMPLETE",
                draws[2]: None,
                draws[3]: "COMPLETE",
            },
        )
        _add_run(
            connection,
            run_id="failed",
            lottery="BIG_LOTTO",
            strategy_id="failed-cell",
            draw_ids=draws,
            statuses={
                draws[0]: "COMPLETE",
                draws[1]: "FAILED",
                draws[2]: "COMPLETE",
                draws[3]: "COMPLETE",
            },
        )
    result = preview.preview_database(database)
    strategies = {
        item["strategy_id"]: item
        for lottery in result["lotteries"]
        for item in lottery["strategies"]
    }
    assert strategies["warmup-only"]["windows"]["FULL"]["has_rank"] is True
    assert {gap["type"] for gap in strategies["warmup-only"]["windows"]["FULL"]["gaps"]} == {
        "NOT_ELIGIBLE"
    }
    assert strategies["middle-gap"]["windows"]["FULL"]["has_rank"] is False
    assert strategies["middle-gap"]["windows"]["FULL"]["gaps"] == [
        {"type": "MISSING", "position": "middle", "count": 1, "draw_ids": [draws[2]]}
    ]
    assert strategies["failed-cell"]["windows"]["FULL"]["gaps"] == [
        {"type": "FAILED", "position": "middle", "count": 1, "draw_ids": [draws[1]]}
    ]


def test_multiple_execution_versions_are_undetermined(tmp_path: Path) -> None:
    database = tmp_path / "versions.sqlite3"
    _create_stage(database)
    draw_id = _draw_ids(300, 1)[0]
    with sqlite3.connect(database) as connection:
        for run_id, execution in (("first", "execution-a"), ("second", "execution-b")):
            _add_run(
                connection,
                run_id=run_id,
                lottery="BIG_LOTTO",
                strategy_id="two-executions",
                draw_ids=[draw_id],
                statuses={draw_id: "COMPLETE"},
                execution_version=execution,
            )
    result = preview.preview_database(database)
    strategy = result["lotteries"][0]["strategies"][0]
    assert strategy["windows"]["FULL"]["has_rank"] is None
    assert strategy["windows"]["FULL"]["gaps"][0]["type"] == "MULTIPLE_EXECUTION_VERSIONS"


def test_empty_database_and_future_draws_are_not_ranked_or_read(tmp_path: Path) -> None:
    empty = tmp_path / "empty.sqlite3"
    _create_stage(empty)
    assert preview.main([str(empty), "--json", "--expect-full-ranked", "0"]) == 0

    database = tmp_path / "upper-bound.sqlite3"
    _create_stage(database)
    with sqlite3.connect(database) as connection:
        safe_draw = "115000011"
        _add_run(
            connection,
            run_id="safe",
            lottery="BIG_LOTTO",
            strategy_id="safe-strategy",
            draw_ids=[safe_draw],
            statuses={safe_draw: "COMPLETE"},
        )
        future_draw = "115000012"
        _add_run(
            connection,
            run_id="future",
            lottery="BIG_LOTTO",
            strategy_id="future-strategy",
            draw_ids=[future_draw],
            statuses={future_draw: "COMPLETE"},
        )
        for lottery, draw_id in (
            ("DAILY_539", "115000103"),
            ("POWER_LOTTO", "114000066"),
        ):
            _add_run(
                connection,
                run_id=f"future-{lottery}",
                lottery=lottery,
                strategy_id=f"future-{lottery}",
                draw_ids=[draw_id],
                statuses={draw_id: "COMPLETE"},
            )
    result = preview.preview_database(database)
    strategies = [strategy for lottery in result["lotteries"] for strategy in lottery["strategies"]]
    assert [strategy["strategy_id"] for strategy in strategies] == ["safe-strategy"]


def test_fixed_geometry_expectation_does_not_change_rank_presence(tmp_path: Path) -> None:
    database = tmp_path / "fixed-expectation.sqlite3"
    _create_stage(database)
    draw_id = _draw_ids(400, 1)[0]
    with sqlite3.connect(database) as connection:
        _add_run(
            connection,
            run_id="fixed",
            lottery="BIG_LOTTO",
            strategy_id="fixed",
            draw_ids=[draw_id],
            statuses={draw_id: "COMPLETE"},
        )
    first = preview.preview_database_with_expectation(
        database, BigLottoExpectations(Fraction(1, 100), Fraction(1, 50))
    )
    second = preview.preview_database_with_expectation(
        database, BigLottoExpectations(Fraction(1, 3), Fraction(2, 3))
    )
    first_status = first["lotteries"][0]["strategies"][0]["windows"]
    second_status = second["lotteries"][0]["strategies"][0]["windows"]
    assert {window: item["has_rank"] for window, item in first_status.items()} == {
        window: item["has_rank"] for window, item in second_status.items()
    }
