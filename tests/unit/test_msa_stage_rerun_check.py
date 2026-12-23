from __future__ import annotations

import json
import os
import sqlite3
import subprocess
from datetime import date, timedelta
from pathlib import Path
from typing import cast

from tools.msa_stage_rerun_check import (
    STATUS_NO_RERUN,
    STATUS_RERUN,
    STATUS_UNKNOWN,
    StrategyRuntime,
    analyze_stage_databases,
    head_matches_origin_main,
)

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw, ReplayEvaluation, ReplayTicket

STRATEGY_ID = "test_strategy"
STRATEGY_VERSION = "v1"
SOURCE_IDENTITY = "source-sha256"


def _runtime(
    number_start: int = 10,
    source_identity: str = SOURCE_IDENTITY,
    strategy_version: str = STRATEGY_VERSION,
) -> StrategyRuntime:
    def generate(
        history: tuple[ReplayDraw, ...], target: ReplayDraw
    ) -> tuple[ReplayTicket, ...]:
        del history, target
        return (ReplayTicket(1, (number_start, number_start + 1, number_start + 2)),)

    def evaluate(ticket: ReplayTicket, target: ReplayDraw) -> ReplayEvaluation:
        del ticket, target
        return ReplayEvaluation(0, False, False, None)

    return StrategyRuntime(
        strategy_id=STRATEGY_ID,
        strategy_version=strategy_version,
        source_identity=source_identity,
        generate=generate,
        evaluate=evaluate,
    )


def _create_stage_database(
    path: Path,
    *,
    draw_ids: tuple[int, ...] | None = None,
    include_future: bool = False,
) -> Path:
    upper_bound = draw_upper_bound("BIG_LOTTO", DrawReadMode.EXPERIMENT)
    assert upper_bound is not None
    ids = draw_ids or (upper_bound - 2, upper_bound - 1, upper_bound)
    if include_future:
        ids = (*ids, upper_bound + 1)
    connection = sqlite3.connect(path)
    connection.executescript(
        """
        CREATE TABLE replay_backfill_cells (
            cell_identity TEXT, lottery_type TEXT, strategy_id TEXT,
            strategy_version TEXT, target_draw_id TEXT, dataset_identity TEXT,
            execution_status TEXT, execution_version TEXT
        );
        CREATE TABLE replay_backfill_targets (
            lottery_type TEXT, target_draw_id TEXT, target_draw_date TEXT,
            actual_main_numbers_json TEXT, actual_special_numbers_json TEXT
        );
        CREATE TABLE replay_backfill_strategy_inventory (
            lottery_type TEXT, strategy_id TEXT, strategy_version TEXT,
            source_identity TEXT
        );
        CREATE TABLE replay_backfill_tickets (
            cell_identity TEXT, ticket_position INTEGER, main_numbers_json TEXT,
            special_numbers_json TEXT, main_hit_count INTEGER, special_hit INTEGER,
            prize_tier TEXT
        );
        """
    )
    connection.execute(
        "INSERT INTO replay_backfill_strategy_inventory VALUES (?, ?, ?, ?)",
        ("BIG_LOTTO", STRATEGY_ID, STRATEGY_VERSION, SOURCE_IDENTITY),
    )
    first_date = date(2025, 1, 1)
    for offset, draw_id in enumerate(ids):
        draw_id_text = str(draw_id)
        draw_date = (first_date + timedelta(days=offset)).isoformat()
        connection.execute(
            "INSERT INTO replay_backfill_targets VALUES (?, ?, ?, ?, ?)",
            ("BIG_LOTTO", draw_id_text, draw_date, "[1,2,3,4,5,6]", "[7]"),
        )
        cell_identity = f"{STRATEGY_ID}:{draw_id_text}"
        connection.execute(
            "INSERT INTO replay_backfill_cells VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            (
                cell_identity,
                "BIG_LOTTO",
                STRATEGY_ID,
                STRATEGY_VERSION,
                draw_id_text,
                "dataset-v1",
                "COMPLETE",
                "old-execution-version",
            ),
        )
        connection.execute(
            "INSERT INTO replay_backfill_tickets VALUES (?, ?, ?, ?, ?, ?, ?)",
            (
                cell_identity,
                1,
                "[10,11,12]",
                "[]",
                0,
                0,
                None,
            ),
        )
    connection.commit()
    connection.close()
    return path


def _analyze(
    paths: list[Path],
    runtime: StrategyRuntime | None = None,
    *,
    removed_strategy: bool = False,
) -> dict[str, object]:
    selected_runtime = runtime or _runtime()

    def runtime_loader(lottery_type: LotteryType) -> dict[str, StrategyRuntime]:
        assert lottery_type is LotteryType.BIG_LOTTO
        if removed_strategy:
            return {}
        return {selected_runtime.strategy_id: selected_runtime}

    return analyze_stage_databases(
        paths,
        runtime_loader=runtime_loader,
        execution_version_loader=lambda: "new-global-execution-version",
    )


def _strategy_report(report: dict[str, object]) -> dict[str, object]:
    databases = report["databases"]
    assert isinstance(databases, list)
    database_items = cast(list[object], databases)
    first_database = cast(dict[str, object], database_items[0])
    strategies = first_database["strategies"]
    assert isinstance(strategies, list)
    strategy_items = cast(list[object], strategies)
    return cast(dict[str, object], strategy_items[0])


def test_matching_samples_allow_no_rerun_when_only_global_version_changed(
    tmp_path: Path,
) -> None:
    database = _create_stage_database(tmp_path / "stage.sqlite3")

    report = _analyze([database])
    strategy = _strategy_report(report)
    upper_bound = draw_upper_bound("BIG_LOTTO", DrawReadMode.EXPERIMENT)
    assert upper_bound is not None

    assert strategy["status"] == STATUS_NO_RERUN
    assert strategy["execution_version_changed"] is True
    assert strategy["sample_draw_ids"] == [
        str(draw_id)
        for draw_id in (upper_bound - 2, upper_bound - 1, upper_bound)
    ]
    samples = cast(list[object], strategy["samples"])
    assert all(cast(dict[str, object], sample)["match"] is True for sample in samples)
    databases = report["databases"]
    assert isinstance(databases, list)
    database_report = cast(dict[str, object], cast(list[object], databases)[0])
    assert database_report["sha256_before"] == database_report["sha256_after"]
    assert report["exit_code"] == 0


def test_changed_sample_tickets_require_rerun(tmp_path: Path) -> None:
    database = _create_stage_database(tmp_path / "stage.sqlite3")

    report = _analyze([database], _runtime(number_start=20))

    assert _strategy_report(report)["status"] == STATUS_RERUN
    assert report["exit_code"] == 1


def test_changed_source_without_sample_difference_is_unknown(tmp_path: Path) -> None:
    database = _create_stage_database(tmp_path / "stage.sqlite3")

    report = _analyze([database], _runtime(source_identity="different-source"))

    assert _strategy_report(report)["status"] == STATUS_UNKNOWN
    assert report["exit_code"] == 2


def test_current_strategy_version_mismatch_is_unknown(tmp_path: Path) -> None:
    database = _create_stage_database(tmp_path / "stage.sqlite3")

    report = _analyze([database], _runtime(strategy_version="v2"))

    assert _strategy_report(report)["status"] == STATUS_UNKNOWN
    assert report["exit_code"] == 2


def test_duplicate_rows_for_same_draw_are_unknown(tmp_path: Path) -> None:
    database = _create_stage_database(tmp_path / "stage.sqlite3")
    with sqlite3.connect(database) as connection:
        row = connection.execute(
            "SELECT lottery_type,strategy_id,strategy_version,target_draw_id,"
            "dataset_identity,execution_status,execution_version "
            "FROM replay_backfill_cells LIMIT 1"
        ).fetchone()
        assert row is not None
        connection.execute(
            "INSERT INTO replay_backfill_cells VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
            ("duplicate-cell", *row),
        )

    report = _analyze([database])

    assert _strategy_report(report)["status"] == STATUS_UNKNOWN
    assert report["exit_code"] == 2


def test_missing_periods_are_reported_separately_from_strategy_change(
    tmp_path: Path,
) -> None:
    upper_bound = draw_upper_bound("BIG_LOTTO", DrawReadMode.EXPERIMENT)
    assert upper_bound is not None
    full = _create_stage_database(tmp_path / "full.sqlite3")
    partial = _create_stage_database(
        tmp_path / "partial.sqlite3", draw_ids=(upper_bound - 2, upper_bound)
    )

    report = _analyze([full, partial])

    summary = cast(dict[str, object], report["summary"])
    gaps = cast(list[object], report["coverage_gaps"])
    gap = cast(dict[str, object], gaps[0])
    assert summary["no_rerun"] == 1
    assert summary["missing_cell_count"] == 1
    assert gap["missing_draw_ids"] == [str(upper_bound - 1)]
    assert report["exit_code"] == 0


def test_future_draw_cells_are_filtered_before_reading(tmp_path: Path) -> None:
    database = _create_stage_database(tmp_path / "stage.sqlite3", include_future=True)

    report = _analyze([database])
    strategy = _strategy_report(report)
    upper_bound = draw_upper_bound("BIG_LOTTO", DrawReadMode.EXPERIMENT)
    assert upper_bound is not None

    sample_draw_ids = cast(list[str], strategy["sample_draw_ids"])
    assert sample_draw_ids[-1] == str(upper_bound)
    assert str(upper_bound + 1) not in sample_draw_ids
    databases = cast(list[object], report["databases"])
    database_report = cast(dict[str, object], databases[0])
    cutoffs = cast(dict[str, object], database_report["draw_read_cutoffs"])
    assert cutoffs["BIG_LOTTO"] == upper_bound


def test_removed_strategy_and_corrupt_database_are_unknown(tmp_path: Path) -> None:
    database = _create_stage_database(tmp_path / "stage.sqlite3")
    removed = _analyze([database], removed_strategy=True)
    assert _strategy_report(removed)["status"] == STATUS_UNKNOWN

    corrupt_path = tmp_path / "corrupt.sqlite3"
    corrupt_path.write_bytes(b"not sqlite")
    corrupt = _analyze([corrupt_path])
    assert cast(dict[str, object], corrupt["summary"])["database_errors"] == 1
    assert corrupt["exit_code"] == 2


def test_commit_outside_origin_main_is_rejected(tmp_path: Path) -> None:
    repository = tmp_path / "repo"
    repository.mkdir()
    templates = tmp_path / "templates"
    templates.mkdir()
    git_environment = os.environ.copy()
    git_environment["GIT_CONFIG_NOSYSTEM"] = "1"
    git_environment["GIT_CONFIG_GLOBAL"] = os.devnull
    git_environment["GIT_TEMPLATE_DIR"] = str(templates)

    def git(*arguments: str) -> str:
        result = subprocess.run(
            ["git", "-C", str(repository), *arguments],
            check=True,
            capture_output=True,
            text=True,
            env=git_environment,
        )
        return result.stdout.strip()

    git("init", "-q")
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "base",
    )
    base = git("rev-parse", "HEAD")
    git("update-ref", "refs/remotes/origin/main", base)
    matches, comparison_commit = head_matches_origin_main(repository)
    assert matches is True
    assert comparison_commit == base
    git(
        "-c",
        "user.name=Test",
        "-c",
        "user.email=test@example.invalid",
        "commit",
        "--allow-empty",
        "-m",
        "off-main",
    )

    matches, reason = head_matches_origin_main(repository)

    assert matches is False
    assert "does not equal" in reason
    assert base in reason


def test_json_report_round_trips_through_json(tmp_path: Path) -> None:
    database = _create_stage_database(tmp_path / "stage.sqlite3")

    report = _analyze([database])

    assert json.loads(json.dumps(report)) == report
