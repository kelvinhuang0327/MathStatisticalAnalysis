from __future__ import annotations

import hashlib
import json
import sqlite3
from collections.abc import Mapping
from datetime import date, timedelta
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest
from tools import msa_stage_full_rank
from tools import msa_stage_rank_preview as preview

from lottolab.application.replay_official_ranking import BigLottoExpectations
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    ExecutionLineageDecision,
    install_cell_lineage_schema,
    install_execution_lineage_schema,
    record_execution_lineage_decision,
)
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


def test_incomplete_status_lookup_handles_sparse_dense_and_other_versions() -> None:
    a = ("BIG_LOTTO", "a", "v1")
    b = ("BIG_LOTTO", "b", "v1")
    with sqlite3.connect(":memory:") as connection:
        connection.execute(
            "CREATE TABLE replay_backfill_cells "
            "(lottery_type TEXT, strategy_id TEXT, strategy_version TEXT, execution_status TEXT)"
        )
        connection.executemany(
            "INSERT INTO replay_backfill_cells VALUES (?,?,?,?)",
            [(*a, "COMPLETE"), (*b, "NOT_ELIGIBLE"), (*a, None)],
        )
        assert msa_stage_full_rank._visibly_incomplete_keys(connection, {a, b}) == set()  # pyright: ignore[reportPrivateUsage]
        connection.executemany(
            "INSERT INTO replay_backfill_cells VALUES (?,?,?,?)",
            [(*a, "TYPED_CLOSURE"), ("BIG_LOTTO", "b", "v2", "FAILED")],
        )
        assert msa_stage_full_rank._visibly_incomplete_keys(connection, {a, b}) == {a}  # pyright: ignore[reportPrivateUsage]
        connection.executemany(
            "INSERT INTO replay_backfill_cells VALUES (?,?,?,?)", [(*b, "FAILED")] * 21
        )
        assert msa_stage_full_rank._visibly_incomplete_keys(connection, {a, b}) == {a, b}  # pyright: ignore[reportPrivateUsage]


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
    ticket_counts: dict[str, int] | None = None,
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
        ticket_count = (ticket_counts or {}).get(draw_id, 1)
        saved_mains = [
            [number + position for number in ticket_main] for position in range(ticket_count)
        ]
        if status == "COMPLETE":
            predicted: list[dict[str, Any]] = [
                {
                    "ticket_position": position,
                    "main_numbers": numbers,
                    "special_number": ticket_special if lottery == "POWER_LOTTO" else None,
                }
                for position, numbers in enumerate(saved_mains, 1)
            ]
            winning: dict[str, Any] = {"main_numbers": main}
            if lottery in ("BIG_LOTTO", "POWER_LOTTO"):
                winning["special_number"] = special[0]
            else:
                winning["special_number"] = None
            payload.update(
                {
                    "expected_native_ticket_count": ticket_count,
                    "predicted_tickets": predicted,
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
            connection.executemany(
                "INSERT INTO replay_backfill_tickets VALUES (?,?,?,?,?,?,?)",
                [
                    (
                        cell_id,
                        position,
                        json.dumps(numbers),
                        json.dumps([] if ticket_special is None else [ticket_special]),
                        None,
                        None,
                        None,
                    )
                    for position, numbers in enumerate(saved_mains, 1)
                ],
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
    availability = preview.preview_database(database, full_only=True)
    expected = {
        (lottery["lottery_type"], strategy["strategy_id"], strategy["strategy_version"]):
            strategy["windows"]["FULL"]
        for lottery in payload["databases"][0]["lotteries"]
        for strategy in lottery["strategies"]
    }
    actual = {
        (lottery["lottery_type"], strategy["strategy_id"], strategy["strategy_version"]):
            strategy["windows"]["FULL"]
        for lottery in availability["lotteries"] for strategy in lottery["strategies"]
    }
    assert json.loads(json.dumps(list(actual.items()))) == json.loads(
        json.dumps(list(expected.items()))
    )
    with pytest.raises(ValueError, match="recount"):
        preview.preview_database(database, full_only=True, include_recount_reference=True)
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


def test_full_rank_inspection_reports_missing_periods(tmp_path: Path) -> None:
    database = tmp_path / "stage.sqlite3"
    _create_stage(database)
    draws = _draw_ids(200, 4)
    with sqlite3.connect(database) as connection:
        _add_run(
            connection, run_id="missing", lottery="BIG_LOTTO", strategy_id="missing",
            draw_ids=draws, statuses={draws[0]: "COMPLETE", draws[1]: None,
                                     draws[2]: "COMPLETE", draws[3]: "COMPLETE"},
        )
    (result,) = msa_stage_full_rank.inspect_stage(database)
    complete = preview.preview_database(database)
    full_only = preview.preview_database(database, full_only=True)
    assert full_only["lotteries"][0]["strategies"][0]["windows"]["FULL"] == (
        complete["lotteries"][0]["strategies"][0]["windows"]["FULL"]
    )
    assert result.ranked is False
    assert result.total_periods == 4
    assert "MISSING" in result.reasons
    assert draws[1] in result.draw_ids


def test_full_rank_gap_details_exclude_legitimate_leading_warmup(tmp_path: Path) -> None:
    database = tmp_path / "stage.sqlite3"
    _create_stage(database)
    draws = _draw_ids(200, 5)
    with sqlite3.connect(database) as connection:
        _add_run(
            connection, run_id="warmup", lottery="BIG_LOTTO", strategy_id="warmup",
            draw_ids=draws, statuses={draws[0]: "NOT_ELIGIBLE", draws[1]: "NOT_ELIGIBLE",
                                     draws[2]: "COMPLETE", draws[3]: None,
                                     draws[4]: "COMPLETE"},
        )
    (result,) = msa_stage_full_rank.inspect_stage(database)
    assert result.ranked is False
    assert result.draw_ids == (draws[3],)
    assert "NOT_ELIGIBLE" not in result.reasons


def test_wrong_warmup_status_remains_a_gap(tmp_path: Path) -> None:
    database = tmp_path / "stage.sqlite3"
    _create_stage(database)
    draws = _draw_ids(200, 3)
    with sqlite3.connect(database) as connection:
        _add_run(
            connection, run_id="wrong", lottery="BIG_LOTTO", strategy_id="wrong",
            draw_ids=draws, statuses={draws[0]: "TYPED_CLOSURE", draws[1]: "NOT_ELIGIBLE",
                                     draws[2]: "COMPLETE"},
        )
    (result,) = msa_stage_full_rank.inspect_stage(database)
    assert result.ranked is False
    assert set(result.draw_ids) == {draws[0], draws[1]}
    assert "TYPED_CLOSURE" in result.reasons


def test_inconsistent_ticket_counts_prevent_full_rank(tmp_path: Path) -> None:
    database = tmp_path / "stage.sqlite3"
    _create_stage(database)
    draws = _draw_ids(200, 3)
    with sqlite3.connect(database) as connection:
        _add_run(
            connection, run_id="tickets", lottery="BIG_LOTTO", strategy_id="tickets",
            draw_ids=draws, statuses=dict.fromkeys(draws, "COMPLETE"),
            ticket_counts={draws[0]: 2, draws[1]: 1, draws[2]: 2},
        )
    (result,) = msa_stage_full_rank.inspect_stage(database)
    assert result.ranked is False
    assert "票數不一致" in result.reasons
    assert draws[1] in result.draw_ids


def test_full_rank_inspection_rejects_a_changed_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "stage.sqlite3"
    _create_stage(database)
    draws = _draw_ids(200, 1)
    with sqlite3.connect(database) as connection:
        _add_run(
            connection, run_id="one", lottery="BIG_LOTTO", strategy_id="one",
            draw_ids=draws, statuses={draws[0]: "COMPLETE"},
        )
    original = preview.preview_database

    def mutate_after_preview(path: Path, *, full_only: bool = False) -> dict[str, Any]:
        result = original(path, full_only=full_only)
        with sqlite3.connect(path) as connection:
            connection.execute(
                "UPDATE replay_backfill_strategy_inventory SET display_name='changed'"
            )
        return result

    monkeypatch.setattr(preview, "preview_database", mutate_after_preview)
    with pytest.raises(ValueError, match="stage changed"):
        msa_stage_full_rank.inspect_stage(database)


def test_full_rank_cache_is_invalidated_when_stage_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    database = tmp_path / "stage.sqlite3"
    _create_stage(database)
    draws = _draw_ids(200, 1)
    with sqlite3.connect(database) as connection:
        _add_run(
            connection, run_id="one", lottery="BIG_LOTTO", strategy_id="one",
            draw_ids=draws, statuses={draws[0]: "COMPLETE"},
        )
    original = preview.preview_database
    calls = 0

    def count_previews(path: Path, *, full_only: bool = False) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return original(path, full_only=full_only)

    monkeypatch.setattr(msa_stage_full_rank, "_clean_revision", lambda: "a" * 40)
    monkeypatch.setattr(preview, "preview_database", count_previews)
    cache = tmp_path / "cache"
    first = msa_stage_full_rank.inspect_stage(database, cache_directory=cache)
    assert msa_stage_full_rank.inspect_stage(database, cache_directory=cache) == first
    assert calls == 1
    cache_file = next(cache.glob("*.json"))
    cache_file.write_text("[]", encoding="utf-8")
    assert msa_stage_full_rank.inspect_stage(database, cache_directory=cache) == first
    assert calls == 2
    with sqlite3.connect(database) as connection:
        connection.execute("UPDATE replay_backfill_strategy_inventory SET display_name='changed'")
    assert msa_stage_full_rank.inspect_stage(database, cache_directory=cache) == first
    assert calls == 3


def test_rank_cache_session_rejects_a_changed_revision(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    revisions = iter(("a" * 40, "b" * 40))

    def next_revision() -> str:
        return next(revisions)

    monkeypatch.setattr(msa_stage_full_rank, "_clean_revision", next_revision)
    with (
        pytest.raises(ValueError, match="ranking code changed"),
        msa_stage_full_rank.RankCacheSession(tmp_path / "cache"),
    ):
        pass


def test_zero_rank_requires_each_strategy_name() -> None:
    bad = (
        msa_stage_full_rank.StageRank(("BIG_LOTTO", "a", "v1"), False, 2, ("缺期",), ("1",)),
        msa_stage_full_rank.StageRank(("BIG_LOTTO", "b", "v1"), False, 2, ("缺期",), ("2",)),
    )
    with pytest.raises(ValueError, match="BIG_LOTTO\\|b\\|v1"):
        msa_stage_full_rank.require_named_zero_rank_exceptions(bad, ("a",))
    assert msa_stage_full_rank.require_named_zero_rank_exceptions(bad, ("a", "b")) == (
        "BIG_LOTTO|a|v1", "BIG_LOTTO|b|v1"
    )
    mixed = (*bad, msa_stage_full_rank.StageRank(("BIG_LOTTO", "c", "v1"), True, 2, (), ()))
    assert msa_stage_full_rank.require_named_zero_rank_exceptions(mixed, ()) == ()


def test_short_window_is_reported_without_blocking() -> None:
    ranks = (
        msa_stage_full_rank.StageRank(("BIG_LOTTO", "short", "v1"), True, 750, (), ()),
        msa_stage_full_rank.StageRank(("BIG_LOTTO", "long", "v1"), True, 2000, (), ()),
    )
    assert any(
        "short" in line and "750" in line for line in msa_stage_full_rank.format_rank_report(ranks)
    )
    assert msa_stage_full_rank.require_named_zero_rank_exceptions(ranks, ()) == ()


def test_real_750_period_stage_is_ranked_and_warned(tmp_path: Path) -> None:
    database = tmp_path / "stage.sqlite3"
    _create_stage(database)
    draws = _draw_ids(200, 750)
    with sqlite3.connect(database) as connection:
        _add_run(
            connection, run_id="short", lottery="BIG_LOTTO", strategy_id="short",
            draw_ids=draws, statuses=dict.fromkeys(draws, "COMPLETE"),
        )
    results = msa_stage_full_rank.inspect_stage(database)
    assert len(results) == 1 and results[0].ranked is True
    assert results[0].total_periods == 750
    assert any("750" in line for line in msa_stage_full_rank.format_rank_report(results))
    assert msa_stage_full_rank.require_named_zero_rank_exceptions(results, ()) == ()


def test_held_execution_is_not_counted_as_an_imported_rank() -> None:
    ranked = (msa_stage_full_rank.StageRank(("BIG_LOTTO", "held", "v1"), True, 1000, (), ()),)
    held = msa_stage_full_rank.apply_activated_holds(
        ranked, (("BIG_LOTTO", "held", "v1", "exec-v2"),)
    )
    assert held[0].ranked is False
    assert "現有血緣將保留此執行版本" in held[0].reasons
    with pytest.raises(ValueError, match="held"):
        msa_stage_full_rank.require_named_zero_rank_exceptions(held, ())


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


def test_preview_never_emits_fixed_expectation_metrics_as_numbers(
    tmp_path: Path, capsys: Any
) -> None:
    database = tmp_path / "fixed-expectation-output.sqlite3"
    _create_stage(database)
    with sqlite3.connect(database) as connection:
        for lottery in LOTTERY_DATA:
            draw_id = "114000050" if lottery == "POWER_LOTTO" else _draw_ids(450, 1)[0]
            _add_run(
                connection,
                run_id=f"fixed-{lottery}",
                lottery=lottery,
                strategy_id=f"fixed-{lottery}",
                draw_ids=[draw_id],
                statuses={draw_id: "COMPLETE"},
            )

    assert preview.main([str(database), "--json", "--include-recount-reference"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["big_lotto_gain_metrics_status"] == "預覽未計算"
    metrics = (
        "exact_expectation",
        "structural_gain",
        "predictive_gain",
        "predictive_gain_ci_low",
        "predictive_gain_ci_high",
        "predictive_gain_p_value",
        "predictive_gain_p_holm",
    )
    rows = payload["databases"][0]["recount_reference_rows"]
    rows_by_lottery = {row["lottery"]: row for row in rows}
    assert set(rows_by_lottery) == set(LOTTERY_DATA)
    assert all(rows_by_lottery["BIG_LOTTO"][field] is None for field in metrics)
    assert all(rows_by_lottery[lottery]["exact_expectation"] is not None
               for lottery in ("DAILY_539", "POWER_LOTTO"))

    assert preview.main([str(database)]) == 0
    text = capsys.readouterr().out
    assert "預覽未計算" in text
    assert "0.02" not in text


def _activate_lineage(database: Path) -> None:
    """Give every single-execution cohort an explicit root, as the official database has."""
    with sqlite3.connect(database) as connection:
        connection.execute("PRAGMA foreign_keys=ON")
        connection.execute("BEGIN IMMEDIATE")
        install_cell_lineage_schema(connection)
        install_execution_lineage_schema(connection)
        cohorts = connection.execute(
            "SELECT lottery_type,strategy_id,strategy_version,MIN(execution_version) "
            "FROM replay_backfill_cells GROUP BY 1,2,3 "
            "HAVING COUNT(DISTINCT execution_version)=1"
        ).fetchall()
        for index, (lottery, strategy, version, execution) in enumerate(cohorts):
            record_execution_lineage_decision(
                connection,
                ExecutionLineageDecision(
                    decision_id=f"activate-{index}",
                    decision_type="ACTIVATE",
                    lottery_type=lottery,
                    strategy_id=strategy,
                    strategy_version=version,
                    execution_version=execution,
                    replacement_execution_version=None,
                    decision_actor="synthetic-test-fixture",
                    decision_basis="explicit synthetic lineage",
                    source_locator="synthetic://stage-rank-preview-test",
                    source_sha256="a" * 64,
                ),
            )
        connection.commit()


def _comparison_fixture(tmp_path: Path) -> tuple[Path, Path]:
    """An official database holding short versions, and a stage with longer ones."""
    official = tmp_path / "official.sqlite3"
    stage = tmp_path / "stage.sqlite3"
    _create_stage(official)
    _create_stage(stage)
    full = _draw_ids(500, 5)
    recent = full[-3:]
    complete: dict[str, str | None] = dict.fromkeys(full, "COMPLETE")
    short: dict[str, str | None] = dict.fromkeys(recent, "COMPLETE")
    with sqlite3.connect(official) as connection:
        for strategy in ("mixed-tickets", "middle-gap", "warmup-only", "two-versions"):
            _add_run(
                connection,
                run_id=f"old-{strategy}",
                lottery="BIG_LOTTO",
                strategy_id=strategy,
                draw_ids=recent,
                statuses=short,
                execution_version="execution-old",
            )
        _add_run(
            connection,
            run_id="old-never-ranked",
            lottery="BIG_LOTTO",
            strategy_id="never-ranked",
            draw_ids=recent,
            statuses={**short, recent[1]: "FAILED"},
            execution_version="execution-old",
        )
        for execution in ("execution-old", "execution-older"):
            _add_run(
                connection,
                run_id=f"unresolved-{execution}",
                lottery="BIG_LOTTO",
                strategy_id="unresolved-lineage",
                draw_ids=recent,
                statuses=short,
                execution_version=execution,
            )
    _activate_lineage(official)
    with sqlite3.connect(stage) as connection:
        _add_run(
            connection,
            run_id="mixed-tickets",
            lottery="BIG_LOTTO",
            strategy_id="mixed-tickets",
            draw_ids=full,
            statuses=complete,
            ticket_counts={draw: 2 for draw in full} | {full[1]: 1},
        )
        for strategy, statuses in (
            ("middle-gap", {**complete, full[2]: None}),
            ("warmup-only", {**complete, full[0]: "NOT_ELIGIBLE", full[1]: "NOT_ELIGIBLE"}),
            ("never-ranked", {**complete, full[2]: "FAILED"}),
            ("unresolved-lineage", {**complete, full[2]: "FAILED"}),
            ("not-in-official", complete),
        ):
            _add_run(
                connection,
                run_id=strategy,
                lottery="BIG_LOTTO",
                strategy_id=strategy,
                draw_ids=full,
                statuses=statuses,
            )
        for execution in ("execution-a", "execution-b"):
            _add_run(
                connection,
                run_id=f"two-{execution}",
                lottery="BIG_LOTTO",
                strategy_id="two-versions",
                draw_ids=full,
                statuses=complete,
                execution_version=execution,
            )
    return official, stage


def _register_official(monkeypatch: pytest.MonkeyPatch, bindings: dict[str, str]) -> None:
    def fake_environment(_environment: Mapping[str, str]) -> dict[str, str]:
        return bindings

    monkeypatch.setattr(preview, "project_database_environment", fake_environment)


def _digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def test_compare_reports_lost_kept_added_and_undetermined(tmp_path: Path, capsys: Any) -> None:
    official, stage = _comparison_fixture(tmp_path)
    before = (_digest(official), _digest(stage))

    # Without the option there is no warning at all.
    assert preview.main([str(stage), "--json"]) == 0
    plain = json.loads(capsys.readouterr().out)
    assert set(plain) == {
        "summary",
        "big_lotto_gain_metrics_status",
        "databases",
        "assertion_passed",
    }
    assert plain["big_lotto_gain_metrics_status"] == "預覽未計算"

    assert preview.main([str(stage), "--official-database", str(official), "--json"]) == 1
    payload = json.loads(capsys.readouterr().out)
    assert {key: payload[key] for key in plain} == plain
    comparison = payload["comparison"]
    assert comparison["counts"] == {"ADDED": 1, "KEPT": 3, "LOST": 2, "UNDETERMINED": 1}
    strategies = {
        item["strategy_id"]: item for item in comparison["databases"][0]["strategies"]
    }
    assert {name: item["verdict"] for name, item in strategies.items()} == {
        "mixed-tickets": "LOST",
        "middle-gap": "LOST",
        "warmup-only": "KEPT",
        "never-ranked": "KEPT",
        "unresolved-lineage": "KEPT",
        "not-in-official": "ADDED",
        "two-versions": "UNDETERMINED",
    }
    reasons = {
        name: [(reason["type"], reason["periods"]) for reason in item["reasons"]]
        for name, item in strategies.items()
    }
    assert reasons["mixed-tickets"] == [("TICKET_COUNT_MISMATCH", 1)]
    assert reasons["middle-gap"] == [("MIDDLE_GAP", 1)]
    assert reasons["warmup-only"] == []
    assert reasons["two-versions"] == [("DUPLICATE_VERSION", 5)]
    assert strategies["warmup-only"]["current"] == {"ranked": True, "rank": 1, "evaluated": 3}
    assert strategies["warmup-only"]["after"] == {"ranked": True, "rank": 1, "evaluated": 3}
    assert strategies["mixed-tickets"]["lost_windows"] == list(preview.WINDOWS)
    # Only a strategy that really is ranked today can be said to lose its rank.
    for name in ("never-ranked", "unresolved-lineage"):
        assert strategies[name]["current"]["ranked"] is False
        assert strategies[name]["after"]["ranked"] is False
        assert strategies[name]["in_official_database"] is True
    assert strategies["not-in-official"]["in_official_database"] is False
    assert (_digest(official), _digest(stage)) == before


def test_compare_exit_code_and_text_output(
    tmp_path: Path, capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    official, stage = _comparison_fixture(tmp_path)
    safe = tmp_path / "safe.sqlite3"
    _create_stage(safe)
    full = _draw_ids(500, 5)
    with sqlite3.connect(safe) as connection:
        _add_run(
            connection,
            run_id="warmup-only",
            lottery="BIG_LOTTO",
            strategy_id="warmup-only",
            draw_ids=full,
            statuses=dict.fromkeys(full, "COMPLETE"),
        )
    _register_official(monkeypatch, {"LOTTOLAB_REPLAY_BACKFILL_DB": str(official)})
    assert preview.main([str(safe), "--compare-official"]) == 0
    output = capsys.readouterr().out
    assert "和正式庫比較: 新增 0, 維持 1, 會失去 0, 無法判定 0" in output

    assert preview.main([str(stage), "--compare-official"]) == 1
    output = capsys.readouterr().out
    assert "和正式庫比較: 新增 1, 維持 3, 會失去 2, 無法判定 1" in output
    assert "票數不一致 1 期 [1 注 1 期, 2 注 4 期]" in output
    assert f"中間缺期 1 期 [{full[2]}]" in output
    assert "版本重複 5 期" in output


def test_compare_reports_stage_strategy_it_cannot_read_as_undetermined(
    tmp_path: Path, capsys: Any
) -> None:
    official = tmp_path / "official.sqlite3"
    stage = tmp_path / "stage.sqlite3"
    _create_stage(official)
    _create_stage(stage)
    _activate_lineage(official)
    with sqlite3.connect(stage) as connection:
        _add_run(
            connection,
            run_id="beyond",
            lottery="BIG_LOTTO",
            strategy_id="beyond-selection-end",
            draw_ids=["115000012"],
            statuses={"115000012": "COMPLETE"},
        )
    assert preview.main([str(stage), "--official-database", str(official), "--json"]) == 1
    [strategy] = json.loads(capsys.readouterr().out)["comparison"]["databases"][0]["strategies"]
    assert strategy["verdict"] == "UNDETERMINED"
    assert [reason["type"] for reason in strategy["reasons"]] == ["NOT_READABLE"]


def test_compare_fails_closed_when_official_database_cannot_be_read(
    tmp_path: Path, capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    _official, stage = _comparison_fixture(tmp_path)
    missing = tmp_path / "missing.sqlite3"
    assert preview.main([str(stage), "--official-database", str(missing)]) == 2
    assert "無法判定" in capsys.readouterr().err
    assert not missing.exists()
    _register_official(monkeypatch, {})
    assert preview.main([str(stage), "--compare-official"]) == 2
    assert "無法判定" in capsys.readouterr().err


def test_compare_treats_confirmed_future_unranked_strategy_as_kept(
    tmp_path: Path, capsys: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    from lottolab.application import strategy_parameter_sources

    official = tmp_path / "official.sqlite3"
    stage = tmp_path / "stage.sqlite3"
    _create_stage(official)
    _create_stage(stage)
    draw_id = _draw_ids(500, 1)[0]
    for db in (official, stage):
        with sqlite3.connect(db) as connection:
            _add_run(
                connection,
                run_id="cf-run",
                lottery="BIG_LOTTO",
                strategy_id="cf-strategy",
                draw_ids=[draw_id],
                statuses={draw_id: "COMPLETE"},
            )
    _activate_lineage(official)
    registry_path = tmp_path / "sources.json"
    registry_path.write_text(
        json.dumps(
            {
                "schema_version": 1,
                "entries": [
                    {
                        "lottery_type": "BIG_LOTTO",
                        "strategy_id": "cf-strategy",
                        "strategy_version": "v1",
                        "category": "BACKTEST_SELECTED",
                        "lookahead_status": "CONFIRMED_FUTURE",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        strategy_parameter_sources, "DEFAULT_PARAMETER_SOURCE_PATH", registry_path
    )
    assert preview.main([str(stage), "--official-database", str(official), "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    [strategy] = payload["comparison"]["databases"][0]["strategies"]
    assert strategy["verdict"] == "KEPT"
    assert strategy["lost_windows"] == []
    assert any(
        reason["type"] == "OFFICIAL_RANKING_EXCLUSION"
        and "CONFIRMED_FUTURE_PARAMETERS" in reason["detail"]
        for reason in strategy["reasons"]
    )
