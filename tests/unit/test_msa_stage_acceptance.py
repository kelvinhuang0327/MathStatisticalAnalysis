# pyright: reportPrivateUsage=false

from __future__ import annotations

import hashlib
import json
import shlex
import sqlite3
from collections.abc import Callable, Sequence
from pathlib import Path

import pytest
from tools import msa_stage_acceptance as acceptance

from lottolab.application.holdout.promotion import selection_upper_bound
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SCHEMA_CHECKSUM,
    SCHEMA_SQL,
    SCHEMA_VERSION,
)
from lottolab.infrastructure.persistence.replay_stage_manifest import (
    STAGE_MANIFEST_VERSION,
)

TARGETS = ("96000001", "96000002", "96000003", "96000004")
STRATEGIES = (("strategy-a", "v1"),)
DIRECT_STRATEGIES = (
    ("legacy_biglotto__backtest_sum_constraint__acb3b118300d__source_order_v1", "v1.0"),
    ("legacy_biglotto__covering_strategy_research__214ecc206fc9__source_order_v1", "v1.0"),
)


def _write_stage(
    path: Path,
    *,
    target_ids: tuple[str, ...] | None = None,
    statuses: dict[tuple[str, str], str] | None = None,
    ticket_counts: dict[tuple[str, str], int] | None = None,
    strategies: tuple[tuple[str, str], ...] = STRATEGIES,
    extra_duplicate_cell: bool = False,
    extra_target: str | None = None,
    missing_cells: frozenset[tuple[str, str]] = frozenset(),
) -> None:
    statuses = statuses or {}
    ticket_counts = ticket_counts or {}
    base_targets = TARGETS if target_ids is None else target_ids
    targets = (*base_targets, *((extra_target,) if extra_target else ()))
    with sqlite3.connect(path) as connection:
        connection.executescript(SCHEMA_SQL)
        connection.execute(
            "INSERT INTO replay_backfill_schema(version,checksum) VALUES (?,?)",
            (SCHEMA_VERSION, SCHEMA_CHECKSUM),
        )
        manifest = {
            "run_id": "run-a",
            "lottery_type": "BIG_LOTTO",
            "target_draw_ids": list(targets),
            "expected_cells": len(targets) * len(strategies),
            "strategies": [
                {"strategy_id": strategy_id, "strategy_version": version}
                for strategy_id, version in strategies
            ],
        }
        connection.execute(
            "INSERT INTO replay_backfill_runs(run_id,manifest_json,expected_cells) "
            "VALUES ('run-a',?,?)",
            (json.dumps(manifest, sort_keys=True), len(targets) * len(strategies)),
        )
        for strategy_index, (strategy_id, version) in enumerate(strategies):
            connection.execute(
                "INSERT INTO replay_backfill_strategy_inventory VALUES "
                "(?,?,?,?,?,?,?,?,?,?,?,?)",
                (
                    "run-a", "BIG_LOTTO", strategy_id, version, strategy_id,
                    "ACTIVE", "READY", "synthetic", 1, len(targets), "READY", "source-a",
                ),
            )
            for target_index, draw_id in enumerate(targets):
                if strategy_index == 0:
                    connection.execute(
                        "INSERT INTO replay_backfill_targets VALUES (?,?,?,?,?,?,?)",
                        (
                            "run-a", "BIG_LOTTO", draw_id,
                            f"2026-01-{target_index + 1:02d}",
                            "[1,2,3,4,5,6]", "[7]", "source-a",
                        ),
                    )
                status = statuses.get((strategy_id, draw_id), "COMPLETE")
                if (strategy_id, draw_id) in missing_cells:
                    continue
                cell_id = f"{strategy_id}:{version}:{draw_id}"
                payload: dict[str, object] = {"source_history_provenance_status": "VERIFIED"}
                if status == "NOT_ELIGIBLE":
                    payload["error_reason"] = "InsufficientHistory: need more history"
                elif status == "UNTRUSTED_NOT_ELIGIBLE":
                    status = "NOT_ELIGIBLE"
                    payload["error_reason"] = "unknown reason"
                connection.execute(
                    "INSERT INTO replay_backfill_cells "
                    "(cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
                    "dataset_identity,target_draw_id,target_draw_date,execution_status,"
                    "result_identity,payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        cell_id, "BIG_LOTTO", strategy_id, version, "exec-v1", "data-v1",
                        draw_id, f"2026-01-{target_index + 1:02d}", status, "result-v1",
                        json.dumps(payload, sort_keys=True),
                    ),
                )
                connection.execute(
                    "INSERT INTO replay_backfill_run_cells VALUES ('run-a',?)", (cell_id,)
                )
                number_of_tickets = ticket_counts.get((strategy_id, draw_id), 5)
                if status == "COMPLETE":
                    for position in range(1, number_of_tickets + 1):
                        connection.execute(
                            "INSERT INTO replay_backfill_tickets "
                            "(cell_identity,ticket_position,main_numbers_json,"
                            "special_numbers_json) "
                            "VALUES (?,?,?,?)",
                            (cell_id, position, "[1,2,3,4,5,6]", "[]"),
                        )
                if extra_duplicate_cell and target_index == 2 and strategy_index == 0:
                    duplicate_id = f"duplicate:{cell_id}"
                    connection.execute(
                        "INSERT INTO replay_backfill_cells "
                        "(cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
                        "dataset_identity,target_draw_id,target_draw_date,execution_status,"
                        "result_identity,payload_json) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            duplicate_id, "BIG_LOTTO", strategy_id, version, "exec-v2", "data-v1",
                            draw_id,
                            f"2026-01-{target_index + 1:02d}",
                            "COMPLETE",
                            "result-v2",
                            "{}",
                        ),
                    )
                    connection.execute(
                        "INSERT INTO replay_backfill_run_cells VALUES ('run-a',?)", (duplicate_id,)
                    )
                    for position in range(1, 6):
                        connection.execute(
                            "INSERT INTO replay_backfill_tickets "
                            "(cell_identity,ticket_position,main_numbers_json,"
                            "special_numbers_json) "
                            "VALUES (?,?,?,?)",
                            (duplicate_id, position, "[1,2,3,4,5,6]", "[]"),
                        )


def _manifest(path: Path, *, task_id: str = "task-a") -> Path:
    digest = hashlib.sha256(path.read_bytes()).hexdigest()
    source = path.parent / "replay-source" / "lottolab.db"
    source_hash = (
        hashlib.sha256(source.read_bytes()).hexdigest() if source.is_file() else "source-a"
    )
    with sqlite3.connect(path) as connection:
        run_id, expected_cells = connection.execute(
            "SELECT run_id,expected_cells FROM replay_backfill_runs"
        ).fetchone()
        strategies = [
            {"strategy_id": str(row[0]), "strategy_version": str(row[1])}
            for row in connection.execute(
                "SELECT strategy_id,strategy_version FROM replay_backfill_strategy_inventory "
                "ORDER BY strategy_id"
            )
        ]
        target_count, first_date, last_date = connection.execute(
            "SELECT COUNT(*),MIN(target_draw_date),MAX(target_draw_date) "
            "FROM replay_backfill_targets"
        ).fetchone()
    manifest_path = path.parent / "MERGE_PENDING.json"
    manifest_path.write_text(
        json.dumps(
            {
                "manifest_version": STAGE_MANIFEST_VERSION,
                "task_id": task_id,
                "db_path": str(path.resolve()),
                "db_sha256": digest,
                "runs": [{
                    "run_id": run_id,
                    "lottery_type": "BIG_LOTTO",
                    "source_hash": source_hash,
                    "expected_counts": {
                        "cells": expected_cells,
                        "targets": target_count,
                        "strategies": len(strategies),
                    },
                    "target_draw_range": {
                        "first_target_draw_date": first_date,
                        "last_target_draw_date": last_date,
                    },
                    "source_records": [{
                        "source_kind": "OFFICIAL_HISTORICAL",
                        "source_locator": str(source) + "#" + source_hash,
                        "source_hash": source_hash,
                    }],
                }],
                "strategies": strategies,
            },
            sort_keys=True,
        ),
        encoding="utf-8",
    )
    return manifest_path


def _valid_rank(*, lost: int = 0, undetermined: int = 0, has_rank: bool = True) -> str:
    return json.dumps(
        {
            "assertion_passed": has_rank,
            "summary": "FULL 1/1" if has_rank else "FULL 0/1",
            "databases": [
                {
                    "lotteries": [
                        {
                            "lottery_type": "BIG_LOTTO",
                            "strategies": [
                                {"windows": {"FULL": {"has_rank": has_rank}}}
                            ],
                        }
                    ]
                }
            ],
            "comparison": {
                "counts": {
                    "ADDED": 0,
                    "KEPT": 1 - lost - undetermined,
                    "LOST": lost,
                    "UNDETERMINED": undetermined,
                }
            },
        }
    )


def _runner(
    tmp_path: Path,
    *,
    merge_outputs: list[acceptance.CommandResult] | None = None,
    rank_output: str | None = None,
    after_merge: Callable[[], None] | None = None,
) -> tuple[acceptance.CommandRunner, list[Sequence[str]]]:
    commands: list[Sequence[str]] = []
    merges = list(merge_outputs or [
        acceptance.CommandResult(
            0,
            "Preflight: ready\n"
            "Owner command (interactive; review it and type y yourself to confirm): "
            + shlex.join(
                [
                    str(tmp_path / "main/.venv/bin/python"),
                    str(tmp_path / "main/tools/msa_merge.py"),
                    "--source",
                    str(tmp_path / "stage.sqlite3"),
                ]
            ),
        )
    ])

    def run(command: Sequence[str], _cwd: Path) -> acceptance.CommandResult:
        commands.append(tuple(command))
        if "msa_stage_rerun_check.py" in command[1]:
            return acceptance.CommandResult(
                0,
                json.dumps(
                    {
                        "summary": {"no_rerun": 1, "rerun": 0, "unknown": 0},
                        "exit_code": 0,
                    }
                ),
            )
        if "msa_stage_rank_preview.py" in command[1]:
            return acceptance.CommandResult(0, rank_output or _valid_rank())
        result = merges.pop(0)
        if after_merge is not None:
            after_merge()
        return result

    return run, commands


def _accept(
    tmp_path: Path,
    *,
    target_ids: tuple[str, ...] | None = None,
    statuses: dict[tuple[str, str], str] | None = None,
    ticket_counts: dict[tuple[str, str], int] | None = None,
    strategies: tuple[tuple[str, str], ...] = STRATEGIES,
    extra_duplicate_cell: bool = False,
    extra_target: str | None = None,
    missing_cells: frozenset[tuple[str, str]] = frozenset(),
    work_exit_code: int | None = 0,
    use_worker_evidence: bool = False,
    worker_status: str = "FINISHED_WITH_GAPS",
    merge_outputs: list[acceptance.CommandResult] | None = None,
    rank_output: str | None = None,
    after_merge: Callable[[], None] | None = None,
    head: tuple[str, str] = ("main", "main"),
    formal_tokens: tuple[tuple[int, int, int, int] | None, ...] = ((1, 2, 3, 4),),
) -> tuple[acceptance.AcceptanceResult, list[Sequence[str]], Path]:
    stage = tmp_path / "stage.sqlite3"
    _write_stage(
        stage,
        target_ids=target_ids,
        statuses=statuses,
        ticket_counts=ticket_counts,
        strategies=strategies,
        extra_duplicate_cell=extra_duplicate_cell,
        extra_target=extra_target,
        missing_cells=missing_cells,
    )
    manifest_path = _manifest(stage)
    main_root = tmp_path / "main"
    worker_evidence: Path | None = None
    if use_worker_evidence:
        replay_log = stage.parent / "replay.log"
        expected_cells = (len(TARGETS) + (1 if extra_target else 0)) * len(strategies)
        replay_log.write_text(
            json.dumps(
                {
                    "status": worker_status,
                    "expected_cells": expected_cells,
                    "newly_calculated_count": expected_cells,
                    "existing_skipped_count": 0,
                    "failed_count": 0,
                },
                sort_keys=True,
            )
            + "\nREPLAY_EXIT 2 2026-12-26 02:11:56\n",
            encoding="utf-8",
        )
        worker_evidence = tmp_path / "worker-evidence.json"
        worker_evidence.write_text(
            json.dumps(
                {
                    "task_id": "task-a",
                    "name": stage.parent.name,
                    "state": "failed",
                    "exit_code": 2,
                    "command": [
                        str(main_root / ".venv/bin/python"),
                        "-B",
                        str(stage.parent.parent / "run_replay.py"),
                        stage.parent.name,
                    ],
                    "stage_sha256": hashlib.sha256(stage.read_bytes()).hexdigest(),
                    "replay_log_sha256": hashlib.sha256(replay_log.read_bytes()).hexdigest(),
                },
                sort_keys=True,
            ),
            encoding="utf-8",
        )
    runner, commands = _runner(
        tmp_path,
        merge_outputs=merge_outputs,
        rank_output=rank_output,
        after_merge=after_merge,
    )
    token_iter = iter(formal_tokens)
    result = acceptance.evaluate_stage(
        stage,
        expected_full_ranked=len(strategies),
        main_root=main_root,
        work_exit_code=work_exit_code,
        worker_evidence=worker_evidence,
        runner=runner,
        head_reader=lambda _root: head,
        formal_token_reader=lambda _root: next(token_iter, formal_tokens[-1]),
    )
    return result, commands, manifest_path


def _direct_worker_case(
    tmp_path: Path,
    *,
    summary_overrides: dict[str, object] | None = None,
    command_override: str | None = None,
) -> tuple[Path, Path, Path]:
    main_root = tmp_path / "main"
    stage_directory = main_root / ".task-data/_scratch/spf3-nonengine-port-land-20261224"
    stage_directory.mkdir(parents=True)
    stage = stage_directory / "replay-stage.db"
    _write_stage(
        stage,
        strategies=DIRECT_STRATEGIES,
        statuses={(strategy_id, TARGETS[0]): "NOT_ELIGIBLE"
                  for strategy_id, _version in DIRECT_STRATEGIES},
        ticket_counts={
            (DIRECT_STRATEGIES[0][0], draw_id): 3 for draw_id in TARGETS[1:]
        } | {
            (DIRECT_STRATEGIES[1][0], draw_id): 40 for draw_id in TARGETS[1:]
        },
    )
    source = stage_directory / "replay-source/lottolab.db"
    source.parent.mkdir()
    source.write_bytes(b"synthetic replay source")
    worktree = tmp_path / "workspace/.task-worktrees/spf1-nonengine-port-fix"
    worktree.mkdir(parents=True)
    strategy_args = " ".join((
        "--strategy-id legacy_biglotto__covering_strategy_research__214ecc206fc9__source_order_v1",
        "--strategy-id legacy_biglotto__backtest_sum_constraint__acb3b118300d__source_order_v1",
    ))
    command = (
        "$M/.venv/bin/python -B $M/tools/msa_heavy_slot.py run --label SPF3-K5-retry -- "
        "env PYTHONPATH=$W/src $M/.venv/bin/python -B -m "
        "lottolab.interfaces.cli.replay_backfill --lottery-type BIG_LOTTO "
        "--source-database $O/replay-source/lottolab.db --database $O/replay-stage.db "
        f"{strategy_args} --start-date 2026-01-01 --end-date 2026-01-04 "
        "--read-mode experiment --batch-size 250"
    )
    script = stage_directory / "run-k5-retry.zsh"
    script.write_text(
        "\n".join((
            "#!/bin/zsh",
            f"M={main_root}",
            f"W={worktree}",
            "O=$M/.task-data/_scratch/spf3-nonengine-port-land-20261224",
            (command_override or command) + " >$O/k5-replay-retry.log 2>&1",
            "rc=$?",
            "printf '%s\\n' \"$rc\" >$O/k5-replay-retry.rc",
            "exit $rc",
        )) + "\n",
        encoding="utf-8",
    )
    summary: dict[str, object] = {
        "run_id": "run-a",
        "status": "FINISHED_WITH_GAPS",
        "expected_cells": 8,
        "processed_cells": 8,
        "pending_cells": 0,
        "failed_count": 0,
        "newly_calculated_count": 8,
        "existing_skipped_count": 0,
        "missing_history_cells": 2,
        "status_counts": {"COMPLETE": 6, "NOT_ELIGIBLE": 2},
    }
    summary.update(summary_overrides or {})
    (stage_directory / "k5-replay-retry.log").write_text(
        json.dumps(summary, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    (stage_directory / "k5-replay-retry.rc").write_text("2\n", encoding="ascii")
    _manifest(stage, task_id="spf3-nonengine-port-land")
    return stage, main_root, script


def _unexpected_runner(
    _command: Sequence[str], _cwd: Path
) -> acceptance.CommandResult:
    raise AssertionError("commands must not run")


def test_progress_separates_leading_warmup_complete_and_ticket_counts(tmp_path: Path) -> None:
    stage = tmp_path / "stage.sqlite3"
    _write_stage(
        stage,
        statuses={("strategy-a", TARGETS[0]): "NOT_ELIGIBLE",
                  ("strategy-a", TARGETS[1]): "NOT_ELIGIBLE"},
    )

    result = acceptance.inspect_stage(stage)

    assert result.complete
    assert result.strategies[0].warmup == 2
    assert result.strategies[0].complete == 2
    assert result.strategies[0].ticket_counts == {5: 2}


def test_inspection_accepts_normal_2093_target_stage(tmp_path: Path) -> None:
    target_ids = tuple(str(96_000_001 + index) for index in range(2093))
    stage = tmp_path / "stage.sqlite3"
    _write_stage(stage, target_ids=target_ids)

    progress = acceptance.inspect_stage(stage)

    assert progress.complete
    assert progress.target_count == 2093
    assert progress.expected_cells == 2093


def test_inspection_limit_rejects_oversized_stage_without_truncated_pass(
    tmp_path: Path,
) -> None:
    target_ids = tuple(
        str(96_000_001 + index)
        for index in range(acceptance.MAX_TARGET_ROWS + 1)
    )
    result, commands, _manifest_path = _accept(tmp_path, target_ids=target_ids)

    assert result.status == "BLOCKED"
    assert "INSPECTION_LIMIT_EXCEEDED" in result.reasons
    assert result.owner_command is None
    assert not commands


def test_inspection_limit_rejects_uniformly_oversized_ticket_cells(
    tmp_path: Path,
) -> None:
    ticket_counts = {
        ("strategy-a", draw_id): acceptance.MAX_TICKETS_PER_CELL + 1
        for draw_id in TARGETS
    }

    result, commands, _manifest_path = _accept(tmp_path, ticket_counts=ticket_counts)

    assert result.status == "BLOCKED"
    assert "INSPECTION_LIMIT_EXCEEDED" in result.reasons
    assert result.owner_command is None
    assert not commands


def test_warmup_only_is_progress_not_ready(tmp_path: Path) -> None:
    statuses = {("strategy-a", draw_id): "NOT_ELIGIBLE" for draw_id in TARGETS}

    result, commands, _manifest_path = _accept(tmp_path, statuses=statuses)

    assert result.status == "IN_PROGRESS"
    assert result.owner_command is None
    assert not commands


@pytest.mark.parametrize(
    ("status", "statuses"),
    [
        ("WORK_EXIT_CODE_UNKNOWN", None),
        ("WORK_EXIT_CODE_NOT_ZERO", 1),
        ("WORK_EXIT_EVIDENCE_REQUIRED", 2),
    ],
)
def test_nonzero_or_unknown_worker_exit_never_passes(
    tmp_path: Path, status: str, statuses: int | None
) -> None:
    result, commands, _manifest_path = _accept(tmp_path, work_exit_code=statuses)

    assert result.status == "BLOCKED"
    assert result.reasons == (status,)
    assert not commands


@pytest.mark.parametrize(
    ("statuses", "reason"),
    [
        ({("strategy-a", TARGETS[0]): "FAILED"}, "FAILED_CELLS"),
        ({("strategy-a", TARGETS[0]): "PARTIAL"}, "NONTERMINAL_CELLS"),
        ({("strategy-a", TARGETS[1]): "UNTRUSTED_NOT_ELIGIBLE"}, "UNTRUSTED_NOT_ELIGIBLE"),
        ({("strategy-a", TARGETS[2]): "NOT_ELIGIBLE"}, "NONLEADING_NOT_ELIGIBLE"),
    ],
)
def test_failed_pending_or_nonleading_warmup_blocks(
    tmp_path: Path, statuses: dict[tuple[str, str], str], reason: str
) -> None:
    result, commands, _manifest_path = _accept(tmp_path, statuses=statuses)

    assert result.status == "IN_PROGRESS"
    assert any(reason in item for item in result.reasons)
    assert not commands


def test_manifest_missing_blocks_without_running_tools(tmp_path: Path) -> None:
    stage = tmp_path / "stage.sqlite3"
    _write_stage(stage)
    manifest_path = _manifest(stage)
    manifest_path.unlink()

    result = acceptance.evaluate_stage(
        stage,
        expected_full_ranked=1,
        work_exit_code=0,
        main_root=tmp_path / "main",
        runner=_unexpected_runner,
        head_reader=lambda _root: ("main", "main"),
        formal_token_reader=lambda _root: (1, 2, 3, 4),
    )

    assert result.status == "BLOCKED"
    assert result.owner_command is None
    assert result.reasons == ("MANIFEST_MISSING_OR_UNSAFE",)


@pytest.mark.parametrize(
    ("mutation", "reason"),
    [
        ("bad_hash", "MANIFEST_IDENTITY_MISMATCH"),
        ("wrong_head", "MAIN_NOT_AT_ORIGIN_MAIN"),
    ],
)
def test_manifest_fingerprint_and_main_head_are_required(
    tmp_path: Path, mutation: str, reason: str
) -> None:
    result, commands, manifest_path = _accept(
        tmp_path,
        head=("main", "origin") if mutation == "wrong_head" else ("main", "main"),
    )
    if mutation == "bad_hash":
        parsed = json.loads(manifest_path.read_text(encoding="utf-8"))
        parsed["db_sha256"] = "0" * 64
        manifest_path.write_text(json.dumps(parsed), encoding="utf-8")
        result = acceptance.evaluate_stage(
            tmp_path / "stage.sqlite3",
            expected_full_ranked=1,
            work_exit_code=0,
            main_root=tmp_path / "main",
            runner=_unexpected_runner,
            head_reader=lambda _root: ("main", "main"),
            formal_token_reader=lambda _root: (1, 2, 3, 4),
        )

    assert result.status == "BLOCKED"
    assert any(reason in item for item in result.reasons)
    assert result.owner_command is None
    if mutation == "wrong_head":
        assert not commands


def test_ticket_count_variation_blocks(tmp_path: Path) -> None:
    result, commands, _manifest_path = _accept(
        tmp_path, ticket_counts={("strategy-a", TARGETS[2]): 4}
    )

    assert result.status == "IN_PROGRESS"
    assert any("TICKET_COUNT_MISMATCH" in item for item in result.reasons)
    assert not commands


def test_ticket_distribution_is_reported_per_strategy(tmp_path: Path) -> None:
    strategies = (("strategy-a", "v1"), ("strategy-b", "v1"))
    stage = tmp_path / "stage.sqlite3"
    _write_stage(
        stage,
        strategies=strategies,
        ticket_counts={("strategy-b", draw_id): 4 for draw_id in TARGETS},
    )

    progress = acceptance.inspect_stage(stage)

    assert progress.complete
    assert progress.strategies[0].ticket_counts == {5: 4}
    assert progress.strategies[1].ticket_counts == {4: 4}


def test_missing_cell_blocks(tmp_path: Path) -> None:
    result, commands, _manifest_path = _accept(
        tmp_path, missing_cells=frozenset({("strategy-a", TARGETS[-1])})
    )

    assert result.status == "IN_PROGRESS"
    assert any("MISSING_CELLS" in item for item in result.reasons)
    assert not commands


def test_duplicate_cell_for_target_blocks(tmp_path: Path) -> None:
    result, commands, _manifest_path = _accept(tmp_path, extra_duplicate_cell=True)

    assert result.status == "IN_PROGRESS"
    assert any("DUPLICATE_TARGET_CELLS" in item for item in result.reasons)
    assert not commands


def test_out_of_selection_target_blocks(tmp_path: Path) -> None:
    outside = str(selection_upper_bound("BIG_LOTTO") + 1)
    result, commands, _manifest_path = _accept(tmp_path, extra_target=outside)

    assert result.status == "IN_PROGRESS"
    assert any(
        "MANIFEST_MATRIX_SIZE_MISMATCH" in reason for reason in result.reasons
    )
    assert not commands


@pytest.mark.parametrize(
    ("rank_output", "reason"),
    [
        (_valid_rank(lost=1), "RANK_OR_COMPARISON_NOT_PASS"),
        (_valid_rank(undetermined=1), "RANK_OR_COMPARISON_NOT_PASS"),
        (_valid_rank(has_rank=False), "RANK_OR_COMPARISON_NOT_PASS"),
        ("not-json", "RANK_PREVIEW_NOT_PASS"),
    ],
)
def test_rank_loss_unknown_or_no_full_rank_blocks(
    tmp_path: Path, rank_output: str, reason: str
) -> None:
    result, commands, _manifest_path = _accept(tmp_path, rank_output=rank_output)

    assert result.status == "BLOCKED"
    assert reason in result.reasons
    assert result.owner_command is None
    assert not any("msa_merge.py" in command[1] for command in commands)


def test_rerun_unknown_blocks(tmp_path: Path) -> None:
    stage = tmp_path / "stage.sqlite3"
    _write_stage(stage)
    _manifest(stage)

    def runner(command: Sequence[str], _cwd: Path) -> acceptance.CommandResult:
        return acceptance.CommandResult(2, json.dumps({"summary": {"no_rerun": 0,
            "rerun": 0, "unknown": 1}, "exit_code": 2}))

    result = acceptance.evaluate_stage(
        stage,
        expected_full_ranked=1,
        main_root=tmp_path / "main",
        work_exit_code=0,
        runner=runner,
        head_reader=lambda _root: ("main", "main"),
        formal_token_reader=lambda _root: (1, 2, 3, 4),
    )

    assert result.status == "BLOCKED"
    assert result.reasons == ("RERUN_CHECK_NOT_PASS",)
    assert result.owner_command is None


def test_only_rank_safe_activated_hold_allows_lineage_check(tmp_path: Path) -> None:
    takeover_output = acceptance.CommandResult(
        0,
        "Preflight: ready\nOwner command (interactive; review it and type y yourself to confirm): "
        + shlex.join(
            [
                str(tmp_path / "main/.venv/bin/python"),
                str(tmp_path / "main/tools/msa_merge.py"),
                "--source",
                str(tmp_path / "stage.sqlite3"),
                "--take-over-lineage",
            ]
        ),
    )
    result, commands, _manifest_path = _accept(
        tmp_path,
        merge_outputs=[
            acceptance.CommandResult(
                1,
                "FAIL activated cohort holds: 1\n"
                "decisions would get execution versions outside their explicit chain, "
                "and the official ranking would hold them; rerun with "
                "--accept-activated-holds\nPreflight: blocked",
            ),
            takeover_output,
        ],
    )

    assert result.status == "READY_FOR_OWNER"
    assert "--take-over-lineage" in (result.owner_command or "")
    assert "--execute" not in (result.owner_command or "")
    assert len([command for command in commands if "msa_merge.py" in command[1]]) == 2


def test_exit_two_is_accepted_only_for_complete_leading_warmup(tmp_path: Path) -> None:
    result, commands, _manifest_path = _accept(
        tmp_path,
        statuses={("strategy-a", TARGETS[0]): "NOT_ELIGIBLE"},
        work_exit_code=2,
        use_worker_evidence=True,
    )

    assert result.status == "READY_FOR_OWNER"
    assert result.work_exit_code == 2
    assert result.work_exit_classification == "EXPECTED_LEADING_WARMUP_EXIT"
    assert result.progress.strategies[0].warmup == 1
    assert result.progress.strategies[0].complete == 3
    assert result.owner_command is not None
    assert len(commands) == 3


def test_direct_spf3_exit_two_evidence_is_bound_to_script_log_and_stage(
    tmp_path: Path,
) -> None:
    stage, main_root, script = _direct_worker_case(tmp_path)
    progress = acceptance.inspect_stage(stage)
    manifest_path, _manifest_hash, task_id = acceptance._manifest_token(stage, progress.sha256)

    classification, evidence_token, log_token = acceptance._direct_replay_warmup_evidence(
        script,
        stage=stage,
        main_root=main_root,
        manifest_path=manifest_path,
        manifest_task_id=task_id,
        stage_sha256=progress.sha256,
        progress=progress,
        work_exit_code=2,
    )

    assert classification == "EXPECTED_LEADING_WARMUP_EXIT"
    assert len(evidence_token) == 64
    assert len(log_token) == 64

    def runner(command: Sequence[str], _cwd: Path) -> acceptance.CommandResult:
        if "msa_stage_rerun_check.py" in command[1]:
            return acceptance.CommandResult(
                0,
                json.dumps({
                    "summary": {"no_rerun": 2, "rerun": 0, "unknown": 0},
                    "exit_code": 0,
                }),
            )
        if "msa_stage_rank_preview.py" in command[1]:
            return acceptance.CommandResult(
                0,
                json.dumps({
                    "assertion_passed": True,
                    "summary": "FULL 2/2",
                    "databases": [{"lotteries": [{
                        "lottery_type": "BIG_LOTTO",
                        "strategies": [
                            {"windows": {"FULL": {"has_rank": True}}},
                            {"windows": {"FULL": {"has_rank": True}}},
                        ],
                    }]}],
                    "comparison": {"counts": {
                        "ADDED": 0, "KEPT": 2, "LOST": 0, "UNDETERMINED": 0,
                    }},
                }),
            )
        return acceptance.CommandResult(
            0,
            "Preflight: ready\n"
            "Owner command (interactive; review it and type y yourself to confirm): "
            + shlex.join([
                str(main_root / ".venv/bin/python"),
                str(main_root / "tools/msa_merge.py"),
                "--source",
                str(stage),
            ]),
        )

    result = acceptance.evaluate_stage(
        stage,
        expected_full_ranked=2,
        main_root=main_root,
        work_exit_code=2,
        direct_worker_script=script,
        runner=runner,
        head_reader=lambda _root: ("main", "main"),
        formal_token_reader=lambda _root: (1, 2, 3, 4),
    )
    assert result.status == "READY_FOR_OWNER", result.reasons
    assert result.work_exit_classification == "EXPECTED_LEADING_WARMUP_EXIT"
    assert result.owner_command is not None


@pytest.mark.parametrize(
    ("summary_overrides", "command_override", "expected_reason"),
    [
        ({"failed_count": 1}, None, "DIRECT_WORK_EXIT_NOT_EXPLAINED_BY_LEADING_WARMUP"),
        ({"pending_cells": 1}, None, "DIRECT_WORK_EXIT_NOT_EXPLAINED_BY_LEADING_WARMUP"),
        (None, "$M/.venv/bin/python -B $M/tools/msa_heavy_slot.py run --label SPF3-K5-retry -- "
         "env PYTHONPATH=$W/src $M/.venv/bin/python -B -m "
         "lottolab.interfaces.cli.replay_backfill --lottery-type BIG_LOTTO "
         "--source-database $O/replay-source/lottolab.db --database $O/replay-stage.db "
         "--strategy-id legacy_biglotto__backtest_sum_constraint__acb3b118300d__source_order_v1 "
         "--strategy-id legacy_biglotto__covering_strategy_research__214ecc206fc9__source_order_v1 "
         "--start-date 2026-01-01 --end-date 2026-01-03 --read-mode experiment --batch-size 250",
         "DIRECT_WORK_EXIT_COMMAND_MISMATCH"),
    ],
)
def test_direct_spf3_exit_two_rejects_mismatched_evidence(
    tmp_path: Path,
    summary_overrides: dict[str, object] | None,
    command_override: str | None,
    expected_reason: str,
) -> None:
    stage, main_root, script = _direct_worker_case(
        tmp_path,
        summary_overrides=summary_overrides,
        command_override=command_override,
    )
    progress = acceptance.inspect_stage(stage)
    manifest_path, _manifest_hash, task_id = acceptance._manifest_token(stage, progress.sha256)

    with pytest.raises(ValueError, match=expected_reason):
        acceptance._direct_replay_warmup_evidence(
            script,
            stage=stage,
            main_root=main_root,
            manifest_path=manifest_path,
            manifest_task_id=task_id,
            stage_sha256=progress.sha256,
            progress=progress,
            work_exit_code=2,
        )


@pytest.mark.parametrize(
    ("worker_status", "statuses", "expected_status", "reason"),
    [
        ("COMPLETED", {("strategy-a", TARGETS[0]): "NOT_ELIGIBLE"}, "BLOCKED",
         "WORK_EXIT_NOT_EXPLAINED_BY_LEADING_WARMUP"),
        ("FINISHED_WITH_GAPS", {("strategy-a", TARGETS[2]): "NOT_ELIGIBLE"}, "IN_PROGRESS",
         "NONLEADING_NOT_ELIGIBLE"),
    ],
)
def test_exit_two_evidence_with_wrong_status_or_gap_is_rejected(
    tmp_path: Path,
    worker_status: str,
    statuses: dict[tuple[str, str], str],
    expected_status: str,
    reason: str,
) -> None:
    result, commands, _manifest_path = _accept(
        tmp_path,
        statuses=statuses,
        work_exit_code=2,
        use_worker_evidence=True,
        worker_status=worker_status,
    )

    assert result.status == expected_status
    assert any(reason in item for item in result.reasons)
    assert result.owner_command is None
    assert not commands


def test_other_merge_failure_never_tries_takeover(tmp_path: Path) -> None:
    result, commands, _manifest_path = _accept(
        tmp_path,
        merge_outputs=[acceptance.CommandResult(1, "FAIL space: insufficient\nPreflight: blocked")],
    )

    assert result.status == "BLOCKED"
    assert result.owner_command is None
    assert len([command for command in commands if "msa_merge.py" in command[1]]) == 1


def test_multiple_merge_failures_never_try_takeover(tmp_path: Path) -> None:
    result, commands, _manifest_path = _accept(
        tmp_path,
        merge_outputs=[
            acceptance.CommandResult(
                1,
                "FAIL activated cohort holds: 1\nFAIL space: insufficient\n"
                + acceptance.EXPECTED_LINEAGE_HOLD
                + "\n--accept-activated-holds\nPreflight: blocked",
            )
        ],
    )

    assert result.status == "BLOCKED"
    assert result.owner_command is None
    assert len([command for command in commands if "msa_merge.py" in command[1]]) == 1


def test_stage_identity_drift_after_check_blocks_owner_command(tmp_path: Path) -> None:
    _stage_for_mutation = tmp_path / "stage.sqlite3"
    changed = False

    def drift() -> None:
        nonlocal changed
        if not changed:
            _stage_for_mutation.write_bytes(_stage_for_mutation.read_bytes() + b" ")
            changed = True

    result, _commands, _manifest_path = _accept(tmp_path, after_merge=drift)

    assert result.status == "BLOCKED"
    assert result.reasons == ("IDENTITY_CHANGED_DURING_ACCEPTANCE",)
    assert result.owner_command is None


def test_manifest_identity_drift_after_check_blocks_owner_command(tmp_path: Path) -> None:
    manifest_path: Path | None = None

    def drift() -> None:
        assert manifest_path is not None
        manifest_path.write_text(
            manifest_path.read_text(encoding="utf-8") + " ", encoding="utf-8"
        )

    _stage = tmp_path / "stage.sqlite3"
    _write_stage(_stage)
    manifest_path = _manifest(_stage)
    runner, _commands = _runner(tmp_path, after_merge=drift)
    result = acceptance.evaluate_stage(
        _stage,
        expected_full_ranked=1,
        main_root=tmp_path / "main",
        work_exit_code=0,
        runner=runner,
        head_reader=lambda _root: ("main", "main"),
        formal_token_reader=lambda _root: (1, 2, 3, 4),
    )

    assert result.status == "BLOCKED"
    assert result.reasons == ("IDENTITY_CHANGED_DURING_ACCEPTANCE",)
    assert result.owner_command is None


def test_main_change_after_preview_blocks_owner_command(tmp_path: Path) -> None:
    heads = iter((("main", "main"), ("changed", "main")))
    stage = tmp_path / "stage.sqlite3"
    _write_stage(stage)
    _manifest(stage)
    runner, _ = _runner(tmp_path)
    result = acceptance.evaluate_stage(
        stage,
        expected_full_ranked=1,
        main_root=tmp_path / "main",
        work_exit_code=0,
        runner=runner,
        head_reader=lambda _root: next(heads),
        formal_token_reader=lambda _root: (1, 2, 3, 4),
    )

    assert result.status == "BLOCKED"
    assert result.reasons == ("IDENTITY_CHANGED_DURING_ACCEPTANCE",)
    assert result.owner_command is None


@pytest.mark.parametrize(
    "tokens",
    [((1, 2, 3, 4), (1, 2, 3, 5)), (None,)],
)
def test_formal_database_identity_is_required_and_stable(
    tmp_path: Path,
    tokens: tuple[tuple[int, int, int, int] | None, ...],
) -> None:
    if tokens == (None,):
        result, commands, _manifest_path = _accept(tmp_path, formal_tokens=tokens)
        assert result.reasons == ("FORMAL_DATABASE_UNVERIFIED",)
        assert not commands
    else:
        result, _commands, _manifest_path = _accept(tmp_path, formal_tokens=tokens)
        assert result.reasons == ("IDENTITY_CHANGED_DURING_ACCEPTANCE",)
        assert result.owner_command is None


def test_owner_command_is_only_returned_after_all_gates_pass(tmp_path: Path) -> None:
    result, commands, _manifest_path = _accept(tmp_path)

    assert result.status == "READY_FOR_OWNER"
    assert result.work_exit_code == 0
    assert result.preflight == "READY"
    assert result.owner_command is not None
    assert "--execute" not in result.owner_command
    assert len(commands) == 3
