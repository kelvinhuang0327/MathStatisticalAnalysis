from __future__ import annotations

import argparse
import json
import sqlite3
from pathlib import Path

from tools.msa_import_plan import build_plan, render_markdown


def _coverage(path: Path, *, identities: list[tuple[str, str, str]] | None = None) -> Path:
    rows = [
        {
            "lottery_type": lottery,
            "strategy_id": strategy_id,
            "strategy_version": version,
            "disposition": "COVERED",
            "history_depth": {"fully_covered_by_any_row": False},
        }
        for lottery, strategy_id, version in identities or [("BIG_LOTTO", "known", "v1")]
    ]
    payload = {
        "lotteries": {
            "BIG_LOTTO": {
                "identity_dispositions": rows,
                "history_depth": {"visible_draws": 2},
            }
        },
        "totals": {
            "policy_denominator": 2,
            "valid_covered_identities": 1,
            "history_depth": {
                "full_coverage_count": 0,
                "visible_draws_by_lottery": {"BIG_LOTTO": 2},
            },
        },
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _database(path: Path, statuses: list[str], *, strategy_id: str = "known") -> Path:
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE replay_backfill_cells (
            cell_identity TEXT PRIMARY KEY, lottery_type TEXT, strategy_id TEXT,
            strategy_version TEXT, execution_version TEXT, dataset_identity TEXT,
            target_draw_id TEXT, execution_status TEXT
        );
        CREATE TABLE replay_backfill_run_cells (run_id TEXT, cell_identity TEXT);
        CREATE TABLE replay_backfill_runs (run_id TEXT, expected_cells INTEGER, manifest_json TEXT);
        CREATE TABLE replay_backfill_targets (run_id TEXT, lottery_type TEXT, target_draw_id TEXT);
        CREATE TABLE replay_backfill_strategy_inventory (
            run_id TEXT, lottery_type TEXT, strategy_id TEXT, strategy_version TEXT
        );
        """
    )
    connection.execute("INSERT INTO replay_backfill_runs VALUES ('run', ?, '{}')", (len(statuses),))
    connection.execute(
        "INSERT INTO replay_backfill_strategy_inventory VALUES ('run','BIG_LOTTO',?,'v1')",
        (strategy_id,),
    )
    for index, status in enumerate(statuses, start=1):
        draw_id = f"10000000{index}"
        connection.execute(
            "INSERT INTO replay_backfill_targets VALUES ('run','BIG_LOTTO',?)", (draw_id,)
        )
        if status == "MISSING":
            continue
        identity = f"cell-{index}"
        connection.execute(
            "INSERT INTO replay_backfill_cells VALUES (?,?,?,?,?,?,?,?)",
            (identity, "BIG_LOTTO", strategy_id, "v1", "exec-v1", "data-v1", draw_id, status),
        )
        connection.execute("INSERT INTO replay_backfill_run_cells VALUES ('run',?)", (identity,))
    connection.commit()
    connection.close()
    return path


def _args(
    tmp_path: Path,
    *,
    stage: list[str],
    reference: list[str] | None = None,
    deferred: list[str] | None = None,
    compare_pair: list[str] | None = None,
) -> argparse.Namespace:
    return argparse.Namespace(
        coverage_json=str(_coverage(tmp_path / "coverage.json")),
        stage=stage,
        reference=reference or [],
        compare_pair=compare_pair or [],
        strategy_filter=[],
        do_not_activate=deferred or [],
        project_root=str(tmp_path),
        json_out=str(tmp_path / "plan.json"),
        markdown_out=str(tmp_path / "plan.md"),
    )


def test_overlap_between_two_stages_excludes_both_from_merge_plan(tmp_path: Path) -> None:
    first = _database(tmp_path / "first.sqlite3", ["COMPLETE"])
    second = _database(tmp_path / "second.sqlite3", ["COMPLETE"])

    plan = build_plan(_args(tmp_path, stage=[f"first={first}", f"second={second}"]))

    assert plan["summary"]["overlap_pair_count"] == 1
    assert plan["summary"]["overlap_cell_count"] == 1
    assert plan["summary"]["ready_stage_count"] == 0
    assert all(source["status"] == "OVERLAP" for source in plan["sources"])


def test_failed_cell_after_leading_warmup_blocks_source(tmp_path: Path) -> None:
    stage = _database(tmp_path / "failed.sqlite3", ["NOT_ELIGIBLE", "COMPLETE", "FAILED"])

    plan = build_plan(_args(tmp_path, stage=[f"failed={stage}"]))
    strategy = plan["sources"][0]["strategies"][0]

    assert strategy["leading_warmup_cells"] == 1
    assert strategy["failed_cells"] == 1
    assert strategy["gaps_after_warmup"] == 1
    assert plan["summary"]["ready_stage_count"] == 0


def test_only_leading_warmup_is_allowed_and_counted(tmp_path: Path) -> None:
    stage = _database(tmp_path / "warmup.sqlite3", ["NOT_ELIGIBLE", "COMPLETE"])

    plan = build_plan(_args(tmp_path, stage=[f"warmup={stage}"]))

    strategy = plan["sources"][0]["strategies"][0]
    assert strategy["leading_warmup_cells"] == 1
    assert strategy["gaps_after_warmup"] == 0
    assert plan["summary"]["ready_stage_count"] == 1
    assert all("--check" in command and "--execute" not in command for command in plan["commands"])


def test_space_check_reports_volume_and_ready_source_size(tmp_path: Path) -> None:
    stage = _database(tmp_path / "ready.sqlite3", ["COMPLETE"])

    plan = build_plan(_args(tmp_path, stage=[f"ready={stage}"]))
    report = render_markdown(plan)

    assert plan["space_check"]["available_bytes"] > 0
    assert plan["summary"]["ready_stage_bytes"] == stage.stat().st_size
    assert "空間快照" in report


def test_outside_denominator_stage_does_not_inflate_coverage_projection(tmp_path: Path) -> None:
    stage = _database(tmp_path / "outside.sqlite3", ["COMPLETE"], strategy_id="outside")

    plan = build_plan(_args(tmp_path, stage=[f"outside={stage}"]))

    assert plan["summary"]["ready_stage_count"] == 1
    assert plan["summary"]["outside_denominator_count"] == 1
    assert plan["projection"]["coverage_after_ready_stages"] == 1


def test_merge_commands_put_takeover_before_new_strategy(tmp_path: Path) -> None:
    new_strategy = _database(tmp_path / "new.sqlite3", ["COMPLETE"], strategy_id="new")
    takeover = _database(tmp_path / "takeover.sqlite3", ["COMPLETE"])

    plan = build_plan(
        _args(
            tmp_path,
            stage=[f"new-first={new_strategy}", f"takeover-last={takeover}"],
        )
    )

    commands = plan["commands"]
    assert "takeover.sqlite3" in commands[0]
    assert "--take-over-lineage" in commands[0]
    assert "new.sqlite3" in commands[1]
    assert "--take-over-lineage" not in commands[1]
    assert "--activate-single-version-cohorts --check" in commands[2]


def test_draw_cutoff_uses_numeric_order_and_does_not_read_later_periods(tmp_path: Path) -> None:
    stage = _database(tmp_path / "bounded.sqlite3", ["COMPLETE", "COMPLETE"])
    connection = sqlite3.connect(stage)
    connection.execute(
        "UPDATE replay_backfill_targets SET target_draw_id='96000002' "
        "WHERE target_draw_id='100000001'"
    )
    connection.execute(
        "UPDATE replay_backfill_targets SET target_draw_id='115000012' "
        "WHERE target_draw_id='100000002'"
    )
    connection.execute(
        "UPDATE replay_backfill_cells SET target_draw_id='96000002' "
        "WHERE target_draw_id='100000001'"
    )
    connection.execute(
        "UPDATE replay_backfill_cells SET target_draw_id='115000012' "
        "WHERE target_draw_id='100000002'"
    )
    connection.commit()
    connection.close()

    plan = build_plan(_args(tmp_path, stage=[f"bounded={stage}"]))

    assert plan["sources"][0]["cell_count"] == 1
    assert plan["sources"][0]["expected_cells"] == 1
    assert plan["sources"][0]["linked_cells"] == 1
    assert plan["sources"][0]["unlinked_cells"] == 0
    assert plan["sources"][0]["strategies"][0]["expected_targets"] == 1
    assert plan["sources"][0]["strategies"][0]["unique_targets"] == 1


def test_reference_filter_scopes_expected_and_linked_cells(tmp_path: Path) -> None:
    database = tmp_path / "filtered.sqlite3"
    connection = sqlite3.connect(database)
    connection.executescript(
        """
        CREATE TABLE replay_backfill_cells (
            cell_identity TEXT PRIMARY KEY, lottery_type TEXT, strategy_id TEXT,
            strategy_version TEXT, execution_version TEXT, dataset_identity TEXT,
            target_draw_id TEXT, execution_status TEXT
        );
        CREATE TABLE replay_backfill_run_cells (run_id TEXT, cell_identity TEXT,
            PRIMARY KEY(run_id, cell_identity));
        CREATE TABLE replay_backfill_runs (run_id TEXT, expected_cells INTEGER, manifest_json TEXT);
        CREATE TABLE replay_backfill_targets (run_id TEXT, lottery_type TEXT, target_draw_id TEXT);
        CREATE TABLE replay_backfill_strategy_inventory (
            run_id TEXT, lottery_type TEXT, strategy_id TEXT, strategy_version TEXT
        );
        INSERT INTO replay_backfill_runs VALUES ('run', 4, '{}');
        INSERT INTO replay_backfill_targets VALUES
            ('run','BIG_LOTTO','96000001'),('run','BIG_LOTTO','96000002');
        INSERT INTO replay_backfill_strategy_inventory VALUES
            ('run','BIG_LOTTO','selected','v1'),('run','BIG_LOTTO','other','v1');
        INSERT INTO replay_backfill_cells VALUES
            ('selected-1','BIG_LOTTO','selected','v1','exec-v1','data-v1','96000001','COMPLETE'),
            ('selected-2','BIG_LOTTO','selected','v1','exec-v1','data-v1','96000002','COMPLETE'),
            ('other-1','BIG_LOTTO','other','v1','exec-v1','data-v1','96000001','COMPLETE'),
            ('other-2','BIG_LOTTO','other','v1','exec-v1','data-v1','96000002','COMPLETE');
        INSERT INTO replay_backfill_run_cells VALUES
            ('run','selected-1'),('run','selected-2'),('run','other-1'),('run','other-2');
        """
    )
    connection.commit()
    connection.close()

    args = _args(tmp_path, stage=[], reference=[f"filtered={database}"])
    args.strategy_filter = ["filtered=selected"]

    plan = build_plan(args)

    source = plan["sources"][0]
    assert source["cell_count"] == 2
    assert source["expected_cells"] == 2
    assert source["linked_cells"] == 2
    assert source["unlinked_cells"] == 0


def test_markdown_reports_strategy_draw_overlap_even_when_cells_differ(tmp_path: Path) -> None:
    left = _database(tmp_path / "left.sqlite3", ["COMPLETE"])
    right = _database(tmp_path / "right.sqlite3", ["COMPLETE"])
    connection = sqlite3.connect(right)
    connection.execute("UPDATE replay_backfill_cells SET execution_version='exec-v2'")
    connection.commit()
    connection.close()

    args = _args(
        tmp_path,
        stage=[],
        reference=[f"left={left}", f"right={right}"],
        compare_pair=["left,right"],
    )
    plan = build_plan(args)
    report = render_markdown(plan)

    assert plan["source_comparisons"][0]["overlapping_strategy_draw_count"] == 1
    assert plan["source_comparisons"][0]["overlapping_exact_cells"] == 0
    assert "策略x期重疊 1;精確 cell 重疊 0" in report


def test_writer_lock_and_journal_are_not_opened(tmp_path: Path) -> None:
    locked = _database(tmp_path / "locked.sqlite3", ["COMPLETE"])
    journaled = _database(tmp_path / "journaled.sqlite3", ["COMPLETE"])
    Path(str(locked) + ".writer.lock").write_text("active", encoding="utf-8")
    Path(str(journaled) + "-journal").write_text("journal", encoding="utf-8")

    plan = build_plan(_args(tmp_path, stage=[f"locked={locked}", f"journaled={journaled}"]))

    assert [source["status"] for source in plan["sources"]] == [
        "BUSY_OR_JOURNALED",
        "BUSY_OR_JOURNALED",
    ]
    assert plan["summary"]["ready_stage_count"] == 0


def test_strategy_outside_coverage_denominator_is_listed(tmp_path: Path) -> None:
    stage = _database(tmp_path / "outside.sqlite3", ["COMPLETE"], strategy_id="outside")

    plan = build_plan(_args(tmp_path, stage=[f"outside={stage}"]))

    assert plan["summary"]["outside_denominator_count"] == 1
    assert plan["outside_denominator_strategies"][0]["strategy_id"] == "outside"


def test_deferred_strategy_never_gets_activation_command(tmp_path: Path) -> None:
    stage = _database(tmp_path / "deferred.sqlite3", ["COMPLETE"], strategy_id="do-not-turn-on")

    plan = build_plan(_args(tmp_path, stage=[f"deferred={stage}"], deferred=["do-not-turn-on"]))

    assert plan["summary"]["ready_stage_count"] == 1
    assert all("activate" not in command for command in plan["commands"])
    assert all("--execute" not in command for command in plan["commands"])


def test_empty_database_is_reported_without_merge_command(tmp_path: Path) -> None:
    empty = tmp_path / "empty.sqlite3"
    sqlite3.connect(empty).close()

    plan = build_plan(_args(tmp_path, stage=[f"empty={empty}"]))

    assert plan["sources"][0]["status"] == "EMPTY"
    assert plan["summary"]["ready_stage_count"] == 0
    assert plan["commands"] == []


def test_reference_pair_lists_only_strategy_draw_rows_by_strategy(tmp_path: Path) -> None:
    m2 = _database(tmp_path / "m2.sqlite3", ["COMPLETE", "COMPLETE"])
    bl77 = _database(tmp_path / "bl77.sqlite3", ["COMPLETE", "MISSING"])

    plan = build_plan(
        _args(
            tmp_path,
            stage=[],
            reference=[f"m2={m2}", f"bl77={bl77}"],
            compare_pair=["m2,bl77"],
        )
    )

    comparison = plan["source_comparisons"][0]
    assert comparison["left_only_strategy_draw_count"] == 1
    assert comparison["right_only_strategy_draw_count"] == 0
    assert comparison["left_only_by_strategy"][0]["strategy_id"] == "known"
