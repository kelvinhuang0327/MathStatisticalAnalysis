#!/usr/bin/env python3
"""Fail-closed, read-only acceptance for one staged replay database."""

from __future__ import annotations

import argparse
import hashlib
import json
import shlex
import sqlite3
import subprocess
from collections import Counter
from collections.abc import Callable, Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import cast
from urllib.parse import quote

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.infrastructure.persistence.project_database_paths import (
    project_database_environment,
)
from lottolab.infrastructure.persistence.replay_stage_manifest import (
    STAGE_MANIFEST_VERSION,
)


def _main_checkout_root() -> Path:
    """Resolve the shared checkout from the worktree's Git common directory."""
    worktree = Path(__file__).resolve().parents[1]
    common = subprocess.check_output(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=worktree,
        text=True,
    ).strip()
    common_path = Path(common).resolve()
    if common_path.name != ".git":
        raise RuntimeError("MAIN_CHECKOUT_NOT_IDENTIFIED")
    return common_path.parent


EXPECTED_LINEAGE_HOLD = (
    "would get execution versions outside their explicit chain, and the official ranking "
    "would hold them"
)

MAX_TARGET_ROWS = 2500
MAX_STRATEGIES = 32
MAX_EXPECTED_CELLS = 10_000
MAX_TICKETS_PER_CELL = 128


@dataclass(frozen=True, slots=True)
class StrategyProgress:
    strategy_id: str
    strategy_version: str
    expected: int
    complete: int
    warmup: int
    missing: int
    failed: int
    pending: int
    untrusted_not_eligible: int
    nonleading_not_eligible: int
    duplicate_targets: int
    ticket_counts: dict[int, int]
    reasons: tuple[str, ...]

    @property
    def complete_for_ranking(self) -> bool:
        return not self.reasons and self.complete + self.warmup == self.expected


@dataclass(frozen=True, slots=True)
class StageProgress:
    path: str
    sha256: str
    lottery_type: str
    selection_end: int
    run_count: int
    target_count: int
    expected_cells: int
    strategies: tuple[StrategyProgress, ...]
    invalid_target_ids: int
    out_of_bound_targets: int
    has_wal_sidecar: bool
    database_error: str | None = None
    inspection_limit_exceeded: bool = False

    @property
    def complete(self) -> bool:
        return (
            self.database_error is None
            and self.run_count == 1
            and self.target_count > 0
            and self.invalid_target_ids == 0
            and self.out_of_bound_targets == 0
            and not self.inspection_limit_exceeded
            and not self.has_wal_sidecar
            and bool(self.strategies)
            and all(item.complete_for_ranking for item in self.strategies)
        )

    @property
    def reasons(self) -> tuple[str, ...]:
        result: list[str] = []
        if self.database_error:
            result.append("DATABASE_UNREADABLE")
        if self.has_wal_sidecar:
            result.append("WAL_PRESENT")
        if self.run_count != 1:
            result.append("RUN_COUNT_NOT_ONE")
        if self.target_count == 0:
            result.append("NO_TARGETS")
        if self.invalid_target_ids:
            result.append("INVALID_TARGET_IDS")
        if self.out_of_bound_targets:
            result.append("TARGETS_OUTSIDE_SELECTION_END")
        if self.inspection_limit_exceeded:
            result.append("INSPECTION_LIMIT_EXCEEDED")
        if not self.strategies:
            result.append("NO_STRATEGIES")
        for strategy in self.strategies:
            result.extend(f"{strategy.strategy_id}:{reason}" for reason in strategy.reasons)
        return tuple(result)


@dataclass(frozen=True, slots=True)
class CommandResult:
    returncode: int
    stdout: str


@dataclass(frozen=True, slots=True)
class AcceptanceResult:
    status: str
    reasons: tuple[str, ...]
    progress: StageProgress
    rerun_summary: dict[str, object] | None = None
    rank_summary: str | None = None
    comparison: dict[str, int] | None = None
    preflight: str | None = None
    owner_command: str | None = None
    manifest_sha256: str | None = None
    work_exit_code: int | None = None
    work_exit_classification: str | None = None


CommandRunner = Callable[[Sequence[str], Path], CommandResult]
HeadReader = Callable[[Path], tuple[str, str]]


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        while chunk := stream.read(1024 * 1024):
            digest.update(chunk)
    return digest.hexdigest()


def _json_object(value: object) -> dict[str, object] | None:
    if not isinstance(value, dict):
        return None
    mapping = cast(dict[object, object], value)
    if any(not isinstance(key, str) for key in mapping):
        return None
    return cast(dict[str, object], mapping)


def _json_list(value: object) -> list[object] | None:
    return cast(list[object], value) if isinstance(value, list) else None


def _unique_json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    payload: dict[str, object] = {}
    for key, value in pairs:
        if key in payload:
            raise ValueError("duplicate JSON object key")
        payload[key] = value
    return payload


def _trusted_warmup_reason(payload_json: object) -> bool:
    if not isinstance(payload_json, str):
        return False
    try:
        payload = json.loads(payload_json, object_pairs_hook=_unique_json_object)
    except (json.JSONDecodeError, TypeError, ValueError):
        return False
    record = _json_object(payload)
    if record is None or record.get("source_history_provenance_status") != "VERIFIED":
        return False
    reason = record.get("error_reason")
    if not isinstance(reason, str):
        return False
    if reason.startswith("InsufficientHistory: "):
        return bool(reason.removeprefix("InsufficientHistory: ").strip())
    prefix = "INSUFFICIENT_CAUSAL_HISTORY_REQUIRED_"
    if not reason.startswith(prefix):
        return False
    required, separator, observed = reason.removeprefix(prefix).partition("_GOT_")
    return (
        separator == "_GOT_"
        and required.isascii()
        and required.isdigit()
        and int(required) > 0
        and observed.isascii()
        and observed.isdigit()
        and int(observed) < int(required)
    )


def _manifest_token(database: Path, stage_sha256: str) -> tuple[Path, str, str]:
    manifest = database.parent / "MERGE_PENDING.json"
    if manifest.is_symlink() or not manifest.is_file():
        raise ValueError("MANIFEST_MISSING_OR_UNSAFE")
    manifest_hash = _sha256(manifest)
    try:
        parsed: object = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("MANIFEST_INVALID_JSON") from exc
    manifest_object = _json_object(parsed)
    if manifest_object is None:
        raise ValueError("MANIFEST_NOT_OBJECT")
    if (
        manifest_object.get("db_path") != str(database)
        or manifest_object.get("db_sha256") != stage_sha256
        or manifest_object.get("manifest_version") != STAGE_MANIFEST_VERSION
    ):
        raise ValueError("MANIFEST_IDENTITY_MISMATCH")
    task_id = manifest_object.get("task_id")
    if not isinstance(task_id, str) or not task_id:
        raise ValueError("MANIFEST_TASK_ID_MISSING")
    return manifest, manifest_hash, task_id


def _readonly(path: Path) -> sqlite3.Connection:
    encoded = quote(path.resolve(strict=True).as_posix(), safe="/")
    connection = sqlite3.connect(f"file:{encoded}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _expected_cells(connection: sqlite3.Connection, run_id: str) -> int:
    row = connection.execute(
        "SELECT expected_cells FROM replay_backfill_runs WHERE run_id=?", (run_id,)
    ).fetchone()
    if row is None or type(row[0]) is not int or row[0] < 1:
        raise ValueError("RUN_EXPECTED_CELLS_INVALID")
    return row[0]


def inspect_stage(
    database: Path, *, lottery_type: str = "BIG_LOTTO"
) -> StageProgress:
    """Summarize only selection-window statuses and ticket counts, never outcomes."""
    path = database.resolve(strict=True)
    before = _sha256(path)
    end = draw_upper_bound(lottery_type, DrawReadMode.EXPERIMENT)
    if type(end) is not int:
        return StageProgress(
            str(path), before, lottery_type, 0, 0, 0, 0, (), 0, 0, False,
            "SELECTION_BOUND_MISSING",
        )
    has_sidecar = any(
        Path(f"{path}{suffix}").exists() for suffix in ("-wal", "-shm", "-journal")
    )
    if has_sidecar:
        return StageProgress(str(path), before, lottery_type, end, 0, 0, 0, (), 0, 0, True)

    try:
        with _readonly(path) as connection:
            tables = {
                str(row[0])
                for row in connection.execute(
                    "SELECT name FROM sqlite_master WHERE type='table'"
                )
            }
            required = {
                "replay_backfill_runs",
                "replay_backfill_targets",
                "replay_backfill_strategy_inventory",
                "replay_backfill_cells",
                "replay_backfill_run_cells",
                "replay_backfill_tickets",
            }
            if required - tables:
                raise ValueError("REPLAY_TABLES_MISSING")

            run_rows = connection.execute(
                "SELECT DISTINCT r.run_id FROM replay_backfill_runs r "
                "JOIN replay_backfill_strategy_inventory i ON i.run_id=r.run_id "
                "WHERE i.lottery_type=? ORDER BY r.run_id LIMIT 2",
                (lottery_type,),
            ).fetchall()
            run_ids = [str(row[0]) for row in run_rows]
            if len(run_ids) != 1:
                return StageProgress(
                    str(path), before, lottery_type, end, len(run_ids), 0, 0, (),
                    0, 0, False,
                )
            run_id = run_ids[0]
            expected_cells = _expected_cells(connection, run_id)
            inventory = connection.execute(
                "SELECT strategy_id,strategy_version FROM replay_backfill_strategy_inventory "
                "WHERE run_id=? AND lottery_type=? ORDER BY strategy_id,strategy_version LIMIT ?",
                (run_id, lottery_type, MAX_STRATEGIES + 1),
            ).fetchall()
            if len(inventory) > MAX_STRATEGIES or expected_cells > MAX_EXPECTED_CELLS:
                return StageProgress(
                    str(path), before, lottery_type, end, 1, 0, expected_cells, (),
                    0, 0, False, inspection_limit_exceeded=True,
                )
            identities = [(str(row[0]), str(row[1])) for row in inventory]
            targets = connection.execute(
                "SELECT target_draw_id,target_draw_date FROM replay_backfill_targets "
                "WHERE run_id=? AND lottery_type=? "
                "AND CAST(target_draw_id AS INTEGER)<=? "
                "ORDER BY target_draw_date,CAST(target_draw_id AS INTEGER) LIMIT ?",
                (run_id, lottery_type, end, MAX_TARGET_ROWS + 1),
            ).fetchall()
            if len(targets) > MAX_TARGET_ROWS:
                return StageProgress(
                    str(path), before, lottery_type, end, 1, len(targets),
                    expected_cells, (), 0, 0, False,
                    inspection_limit_exceeded=True,
                )
            invalid_targets = 0
            valid_targets: list[tuple[str, str]] = []
            for raw_id, raw_date in targets:
                target_id = str(raw_id) if raw_id is not None else ""
                if not target_id.isascii() or not target_id.isdigit() or int(target_id) < 1:
                    invalid_targets += 1
                    continue
                if int(target_id) > end:
                    continue
                valid_targets.append((target_id, str(raw_date)))
            ordered_targets = [row[0] for row in valid_targets]
            duplicate_manifest_targets = len(ordered_targets) - len(set(ordered_targets))
            strategy_progress: list[StrategyProgress] = []
            unlinked_rows = connection.execute(
                "SELECT c.cell_identity FROM replay_backfill_run_cells rc "
                "JOIN replay_backfill_cells c USING(cell_identity) "
                "WHERE rc.run_id=? AND c.lottery_type=? "
                "AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
                "AND CAST(c.target_draw_id AS INTEGER)<=? AND NOT EXISTS "
                "(SELECT 1 FROM replay_backfill_strategy_inventory i "
                "WHERE i.run_id=? AND i.lottery_type=c.lottery_type "
                "AND i.strategy_id=c.strategy_id AND i.strategy_version=c.strategy_version) "
                "LIMIT ?",
                (run_id, lottery_type, end, run_id, MAX_EXPECTED_CELLS + 1),
            ).fetchall()
            if len(unlinked_rows) > MAX_EXPECTED_CELLS:
                return StageProgress(
                    str(path), before, lottery_type, end, 1, len(ordered_targets),
                    expected_cells, (), invalid_targets, 0, False,
                    inspection_limit_exceeded=True,
                )
            unlinked = len(unlinked_rows)

            for strategy_id, strategy_version in identities:
                rows = connection.execute(
                    "SELECT c.target_draw_id,c.execution_status,"
                    "CASE WHEN c.execution_status='NOT_ELIGIBLE' THEN c.payload_json ELSE NULL END,"
                    "(SELECT COUNT(*) FROM (SELECT t.ticket_position "
                    "FROM replay_backfill_tickets t "
                    "WHERE t.cell_identity=c.cell_identity LIMIT ?)) "
                    "FROM replay_backfill_run_cells rc "
                    "JOIN replay_backfill_cells c USING(cell_identity) "
                    "WHERE rc.run_id=? AND c.lottery_type=? AND c.strategy_id=? "
                    "AND c.strategy_version=? "
                    "AND c.target_draw_id<>'' AND c.target_draw_id NOT GLOB '*[^0-9]*' "
                    "AND CAST(c.target_draw_id AS INTEGER)<=? "
                    "GROUP BY c.cell_identity,c.target_draw_id,c.execution_status "
                    "ORDER BY CAST(c.target_draw_id AS INTEGER) LIMIT ?",
                    (
                        MAX_TICKETS_PER_CELL + 1, run_id, lottery_type, strategy_id,
                        strategy_version, end, MAX_TARGET_ROWS + 1,
                    ),
                ).fetchall()
                if len(rows) > MAX_TARGET_ROWS:
                    return StageProgress(
                        str(path), before, lottery_type, end, 1,
                        len(ordered_targets), expected_cells, (), invalid_targets,
                        0, False, inspection_limit_exceeded=True,
                    )
                by_target: dict[str, tuple[str, int, bool]] = {}
                duplicate_cells = 0
                for raw_id, raw_status, payload_json, raw_ticket_count in rows:
                    if int(raw_ticket_count) > MAX_TICKETS_PER_CELL:
                        return StageProgress(
                            str(path), before, lottery_type, end, 1,
                            len(ordered_targets), expected_cells, (), invalid_targets,
                            0, False, inspection_limit_exceeded=True,
                        )
                    draw_id = str(raw_id)
                    status = str(raw_status)
                    trusted = (
                        _trusted_warmup_reason(payload_json)
                        if status == "NOT_ELIGIBLE"
                        else False
                    )
                    if draw_id in by_target:
                        duplicate_cells += 1
                        continue
                    by_target[draw_id] = (status, int(raw_ticket_count), trusted)

                counts = Counter(item[0] for item in by_target.values())
                ticket_counts = Counter(
                    ticket_count
                    for status, ticket_count, _trusted in by_target.values()
                    if status == "COMPLETE"
                )
                complete = counts["COMPLETE"]
                failed = counts["FAILED"]
                pending = sum(
                    count
                    for status, count in counts.items()
                    if status not in {"COMPLETE", "NOT_ELIGIBLE", "FAILED"}
                )
                missing = sum(target not in by_target for target in ordered_targets)
                warmup = untrusted_not_eligible = nonleading = 0
                seen_nonwarmup = False
                for draw_id in ordered_targets:
                    item = by_target.get(draw_id)
                    if item is None:
                        seen_nonwarmup = True
                        continue
                    status, _ticket_count, trusted = item
                    if status == "NOT_ELIGIBLE":
                        if not trusted:
                            untrusted_not_eligible += 1
                            seen_nonwarmup = True
                        elif seen_nonwarmup:
                            nonleading += 1
                        else:
                            warmup += 1
                    else:
                        seen_nonwarmup = True

                reasons: list[str] = []
                if duplicate_manifest_targets:
                    reasons.append("DUPLICATE_TARGETS")
                if missing:
                    reasons.append("MISSING_CELLS")
                if failed:
                    reasons.append("FAILED_CELLS")
                if pending:
                    reasons.append("NONTERMINAL_CELLS")
                if untrusted_not_eligible:
                    reasons.append("UNTRUSTED_NOT_ELIGIBLE")
                if nonleading:
                    reasons.append("NONLEADING_NOT_ELIGIBLE")
                if duplicate_cells:
                    reasons.append("DUPLICATE_TARGET_CELLS")
                if len(ticket_counts) != 1 or any(count < 1 for count in ticket_counts):
                    reasons.append("TICKET_COUNT_MISMATCH")
                if complete == 0:
                    reasons.append("NO_COMPLETE_CELLS")
                strategy_progress.append(
                    StrategyProgress(
                        strategy_id, strategy_version, len(ordered_targets), complete,
                        warmup, missing, failed, pending, untrusted_not_eligible,
                        nonleading, duplicate_cells, dict(sorted(ticket_counts.items())),
                        tuple(reasons),
                    )
                )
            if expected_cells != len(ordered_targets) * len(identities):
                strategy_progress = [
                    StrategyProgress(
                        item.strategy_id, item.strategy_version, item.expected, item.complete,
                        item.warmup, item.missing, item.failed, item.pending,
                        item.untrusted_not_eligible, item.nonleading_not_eligible,
                        item.duplicate_targets, item.ticket_counts,
                        tuple((*item.reasons, "MANIFEST_MATRIX_SIZE_MISMATCH")),
                    )
                    for item in strategy_progress
                ]
            if unlinked:
                strategy_progress = [
                    StrategyProgress(
                        item.strategy_id, item.strategy_version, item.expected, item.complete,
                        item.warmup, item.missing, item.failed, item.pending,
                        item.untrusted_not_eligible, item.nonleading_not_eligible,
                        item.duplicate_targets, item.ticket_counts,
                        tuple((*item.reasons, "UNLINKED_CELLS")),
                    )
                    for item in strategy_progress
                ]
            after = _sha256(path)
            if after != before:
                raise ValueError("STAGE_CHANGED_DURING_READ")
            return StageProgress(
                str(path), before, lottery_type, end, len(run_ids), len(ordered_targets),
                expected_cells, tuple(strategy_progress), invalid_targets, 0,
                any(
                    Path(f"{path}{suffix}").exists()
                    for suffix in ("-wal", "-shm", "-journal")
                ),
            )
    except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
        return StageProgress(
            str(path), before, lottery_type, end, 0, 0, 0, (), 0, 0,
            any(
                Path(f"{path}{suffix}").exists()
                for suffix in ("-wal", "-shm", "-journal")
            ),
            type(exc).__name__,
        )


def _default_runner(command: Sequence[str], cwd: Path) -> CommandResult:
    result = subprocess.run(
        list(command), cwd=cwd, text=True, stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT, check=False,
    )
    return CommandResult(result.returncode, result.stdout)


def _git_heads(root: Path) -> tuple[str, str]:
    head = subprocess.check_output(
        ["git", "rev-parse", "HEAD"], cwd=root, text=True
    ).strip()
    origin = subprocess.check_output(
        ["git", "rev-parse", "origin/main"], cwd=root, text=True
    ).strip()
    return head, origin


def _json_output(stdout: str) -> dict[str, object] | None:
    try:
        value: object = json.loads(stdout)
    except (json.JSONDecodeError, TypeError):
        return None
    return _json_object(value)


def _owner_command(
    stdout: str, stage: Path, *, takeover: bool, main_root: Path
) -> str | None:
    lines = [line for line in stdout.splitlines() if line.startswith("Owner command ")]
    if len(lines) != 1 or "): " not in lines[0]:
        return None
    command_text = lines[0].split("): ", 1)[1]
    try:
        args = shlex.split(command_text)
    except ValueError:
        return None
    expected = [
        str(main_root / ".venv/bin/python"),
        str(main_root / "tools/msa_merge.py"),
        "--source",
        str(stage),
    ]
    if takeover:
        expected.append("--take-over-lineage")
    return command_text if args == expected else None


def _only_activated_holds(result: CommandResult) -> bool:
    failures = [line for line in result.stdout.splitlines() if line.startswith("FAIL ")]
    return (
        result.returncode != 0
        and len(failures) == 1
        and failures[0].startswith("FAIL activated cohort holds:")
        and EXPECTED_LINEAGE_HOLD in result.stdout
        and "--accept-activated-holds" in result.stdout
        and "Preflight: ready" not in result.stdout
    )


def _warmup_exit_evidence(
    evidence_path: Path | None,
    *,
    stage: Path,
    main_root: Path,
    manifest_task_id: str,
    stage_sha256: str,
    progress: StageProgress,
    work_exit_code: int,
) -> tuple[str, str, str]:
    if evidence_path is None:
        raise ValueError("WORK_EXIT_EVIDENCE_REQUIRED")
    resolved_evidence = evidence_path.resolve(strict=True)
    if evidence_path.is_symlink() or not resolved_evidence.is_file():
        raise ValueError("WORK_EXIT_EVIDENCE_UNSAFE")
    evidence_hash = _sha256(resolved_evidence)
    try:
        evidence_raw: object = json.loads(resolved_evidence.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("WORK_EXIT_EVIDENCE_INVALID_JSON") from exc
    evidence = _json_object(evidence_raw)
    if evidence is None:
        raise ValueError("WORK_EXIT_EVIDENCE_INVALID_JSON")
    command_values = _json_list(evidence.get("command")) or []
    if any(not isinstance(value, str) for value in command_values):
        raise ValueError("WORK_EXIT_COMMAND_MISMATCH")
    command = cast(list[str], command_values)
    expected_command = [
        str(main_root / ".venv/bin/python"),
        "-B",
        str(stage.parent.parent / "run_replay.py"),
        stage.parent.name,
    ]
    if (
        evidence.get("task_id") != manifest_task_id
        or evidence.get("name") != stage.parent.name
        or evidence.get("state") != "failed"
        or evidence.get("exit_code") != work_exit_code
        or work_exit_code != 2
        or command != expected_command
        or evidence.get("stage_sha256") != stage_sha256
    ):
        raise ValueError("WORK_EXIT_EVIDENCE_IDENTITY_MISMATCH")

    replay_log = stage.parent / "replay.log"
    if replay_log.is_symlink() or not replay_log.is_file():
        raise ValueError("WORK_EXIT_LOG_MISSING_OR_UNSAFE")
    log_hash = _sha256(replay_log)
    if evidence.get("replay_log_sha256") != log_hash:
        raise ValueError("WORK_EXIT_LOG_FINGERPRINT_MISMATCH")

    summary: dict[str, object] | None = None
    exit_markers: list[int] = []
    final_nonempty = ""
    try:
        with replay_log.open(encoding="utf-8", errors="replace") as stream:
            for raw_line in stream:
                line = raw_line.strip()
                if not line:
                    continue
                final_nonempty = line
                if line.startswith("REPLAY_EXIT "):
                    parts = line.split(maxsplit=2)
                    if (len(parts) == 2 and parts[1].isascii() and parts[1].isdigit()) or (
                        len(parts) == 3
                        and parts[1].isascii()
                        and parts[1].isdigit()
                        and parts[2]
                    ):
                        exit_markers.append(int(parts[1]))
                    continue
                try:
                    parsed: object = json.loads(line)
                except json.JSONDecodeError:
                    continue
                candidate = _json_object(parsed)
                if candidate is not None and {
                    "status",
                    "expected_cells",
                    "newly_calculated_count",
                    "existing_skipped_count",
                    "failed_count",
                }.issubset(candidate):
                    summary = candidate
    except OSError as exc:
        raise ValueError("WORK_EXIT_LOG_UNREADABLE") from exc
    if len(exit_markers) != 1 or exit_markers[0] != work_exit_code:
        raise ValueError("WORK_EXIT_LOG_MARKER_MISMATCH")
    if not final_nonempty.startswith(f"REPLAY_EXIT {work_exit_code} ") and (
        final_nonempty != f"REPLAY_EXIT {work_exit_code}"
    ):
        raise ValueError("WORK_EXIT_LOG_NOT_TERMINAL")
    if summary is None:
        raise ValueError("WORK_EXIT_SUMMARY_MISSING")
    expected_cells = summary.get("expected_cells")
    newly_calculated = summary.get("newly_calculated_count")
    skipped = summary.get("existing_skipped_count")
    failed = summary.get("failed_count")
    if (
        summary.get("status") != "FINISHED_WITH_GAPS"
        or type(expected_cells) is not int
        or expected_cells != progress.expected_cells
        or type(newly_calculated) is not int
        or type(skipped) is not int
        or type(failed) is not int
        or newly_calculated + skipped != expected_cells
        or failed != 0
        or not any(strategy.warmup for strategy in progress.strategies)
        or not progress.complete
        or any(
            strategy.complete + strategy.warmup != strategy.expected
            or strategy.failed
            or strategy.pending
            or strategy.missing
            or strategy.untrusted_not_eligible
            or strategy.nonleading_not_eligible
            or strategy.duplicate_targets
            or strategy.reasons
            for strategy in progress.strategies
        )
    ):
        raise ValueError("WORK_EXIT_NOT_EXPLAINED_BY_LEADING_WARMUP")
    return "EXPECTED_LEADING_WARMUP_EXIT", evidence_hash, log_hash


def _direct_replay_warmup_evidence(
    script_path: Path | None,
    *,
    stage: Path,
    main_root: Path,
    manifest_path: Path,
    manifest_task_id: str,
    stage_sha256: str,
    progress: StageProgress,
    work_exit_code: int,
) -> tuple[str, str, str]:
    """Verify the historical SPF3 direct replay script, rc, log, and stage binding."""
    if script_path is None:
        raise ValueError("DIRECT_WORK_EXIT_EVIDENCE_REQUIRED")
    if manifest_task_id != "spf3-nonengine-port-land":
        raise ValueError("DIRECT_WORK_EXIT_TASK_ID_MISMATCH")
    if work_exit_code != 2 or script_path != stage.parent / "run-k5-retry.zsh":
        raise ValueError("DIRECT_WORK_EXIT_IDENTITY_MISMATCH")
    if script_path.is_symlink() or not script_path.is_file():
        raise ValueError("DIRECT_WORK_EXIT_SCRIPT_MISSING_OR_UNSAFE")
    log_path = stage.parent / "k5-replay-retry.log"
    rc_path = stage.parent / "k5-replay-retry.rc"
    for path, reason in (
        (log_path, "DIRECT_WORK_EXIT_LOG_MISSING_OR_UNSAFE"),
        (rc_path, "DIRECT_WORK_EXIT_RC_MISSING_OR_UNSAFE"),
    ):
        if path.is_symlink() or not path.is_file():
            raise ValueError(reason)

    script_hash = _sha256(script_path)
    log_hash = _sha256(log_path)
    rc_hash = _sha256(rc_path)
    try:
        script_lines = script_path.read_text(encoding="utf-8").splitlines()
        rc_text = rc_path.read_text(encoding="ascii")
        manifest = _json_object(json.loads(manifest_path.read_text(encoding="utf-8")))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError("DIRECT_WORK_EXIT_EVIDENCE_UNREADABLE") from exc
    if manifest is None:
        raise ValueError("DIRECT_WORK_EXIT_MANIFEST_INVALID")
    if manifest.get("db_path") != str(stage) or manifest.get("db_sha256") != stage_sha256:
        raise ValueError("DIRECT_WORK_EXIT_STAGE_HASH_MISMATCH")
    if rc_text != "2\n":
        raise ValueError("DIRECT_WORK_EXIT_RC_MISMATCH")
    if len(script_lines) != 8 or script_lines[0] != "#!/bin/zsh":
        raise ValueError("DIRECT_WORK_EXIT_SCRIPT_FORMAT_MISMATCH")
    if not script_lines[1].startswith("M=") or not script_lines[2].startswith("W="):
        raise ValueError("DIRECT_WORK_EXIT_SCRIPT_PATH_MISMATCH")
    if script_lines[1] != f"M={main_root}":
        raise ValueError("DIRECT_WORK_EXIT_MAIN_PATH_MISMATCH")
    worktree_raw = script_lines[2].removeprefix("W=")
    worktree = Path(worktree_raw)
    if (
        not worktree.is_absolute()
        or worktree.name != "spf1-nonengine-port-fix"
        or ".task-worktrees" not in worktree.parts
        or worktree.is_symlink()
        or not worktree.is_dir()
    ):
        raise ValueError("DIRECT_WORK_EXIT_WORKTREE_MISMATCH")
    expected_output_assignment = (
        "O=$M/.task-data/_scratch/spf3-nonengine-port-land-20261224"
    )
    if script_lines[3] != expected_output_assignment:
        raise ValueError("DIRECT_WORK_EXIT_OUTPUT_PATH_MISMATCH")
    expected_output = main_root / expected_output_assignment.removeprefix("O=$M/")
    if expected_output.resolve() != stage.parent.resolve():
        raise ValueError("DIRECT_WORK_EXIT_STAGE_PATH_MISMATCH")
    if script_lines[5:] != [
        "rc=$?",
        "printf '%s\\n' \"$rc\" >$O/k5-replay-retry.rc",
        "exit $rc",
    ]:
        raise ValueError("DIRECT_WORK_EXIT_SCRIPT_TERMINATION_MISMATCH")

    runs = _json_list(manifest.get("runs")) or []
    strategies = _json_list(manifest.get("strategies")) or []
    if len(runs) != 1 or len(strategies) != 2:
        raise ValueError("DIRECT_WORK_EXIT_MANIFEST_SCOPE_MISMATCH")
    run = _json_object(runs[0])
    if run is None or run.get("lottery_type") != "BIG_LOTTO":
        raise ValueError("DIRECT_WORK_EXIT_RUN_MISMATCH")
    run_id = run.get("run_id")
    expected_counts = _json_object(run.get("expected_counts")) or {}
    date_range = _json_object(run.get("target_draw_range")) or {}
    expected_target_count = expected_counts.get("targets")
    expected_cell_count = expected_counts.get("cells")
    if (
        not isinstance(run_id, str)
        or type(expected_target_count) is not int
        or type(expected_cell_count) is not int
        or expected_target_count != progress.target_count
        or expected_cell_count != progress.expected_cells
    ):
        raise ValueError("DIRECT_WORK_EXIT_MANIFEST_COUNTS_MISMATCH")
    strategy_ids: list[str] = []
    for raw_strategy in strategies:
        strategy = _json_object(raw_strategy)
        if strategy is None:
            raise ValueError("DIRECT_WORK_EXIT_STRATEGY_MANIFEST_INVALID")
        strategy_id = strategy.get("strategy_id")
        if not isinstance(strategy_id, str):
            raise ValueError("DIRECT_WORK_EXIT_STRATEGY_MANIFEST_INVALID")
        strategy_ids.append(strategy_id)
    if (
        len(set(strategy_ids)) != 2
        or sorted(strategy_ids) != sorted(item.strategy_id for item in progress.strategies)
    ):
        raise ValueError("DIRECT_WORK_EXIT_STRATEGY_MISMATCH")

    source_records = _json_list(run.get("source_records")) or []
    official_sources = [
        _json_object(item)
        for item in source_records
        if (_json_object(item) or {}).get("source_kind") == "OFFICIAL_HISTORICAL"
    ]
    if len(official_sources) != 1 or official_sources[0] is None:
        raise ValueError("DIRECT_WORK_EXIT_SOURCE_MISMATCH")
    locator = official_sources[0].get("source_locator")
    source_hash = run.get("source_hash")
    if (
        not isinstance(locator, str)
        or "#" not in locator
        or not isinstance(source_hash, str)
        or len(source_hash) != 64
        or any(character not in "0123456789abcdef" for character in source_hash)
        or official_sources[0].get("source_hash") != source_hash
        or not locator.endswith("#" + source_hash)
    ):
        raise ValueError("DIRECT_WORK_EXIT_SOURCE_MISMATCH")
    source_database = Path(locator.partition("#")[0])
    if (
        not source_database.is_absolute()
        or source_database.is_symlink()
        or source_database.parent != stage.parent / "replay-source"
    ):
        raise ValueError("DIRECT_WORK_EXIT_SOURCE_MISMATCH")
    start_date = date_range.get("first_target_draw_date")
    end_date = date_range.get("last_target_draw_date")
    if not isinstance(start_date, str) or not isinstance(end_date, str):
        raise ValueError("DIRECT_WORK_EXIT_DATE_RANGE_MISSING")

    command_line = script_lines[4]
    redirection = " >$O/k5-replay-retry.log 2>&1"
    if not command_line.endswith(redirection):
        raise ValueError("DIRECT_WORK_EXIT_LOG_REDIRECTION_MISMATCH")
    expanded = command_line.removesuffix(redirection)
    expanded = expanded.replace("$M", str(main_root)).replace("$W", str(worktree))
    expanded = expanded.replace("$O", str(stage.parent))
    try:
        command = shlex.split(expanded)
    except ValueError as exc:
        raise ValueError("DIRECT_WORK_EXIT_COMMAND_INVALID") from exc
    prefix = [
        str(main_root / ".venv/bin/python"), "-B",
        str(main_root / "tools/msa_heavy_slot.py"), "run", "--label", "SPF3-K5-retry",
        "--", "env", f"PYTHONPATH={worktree}/src",
        str(main_root / ".venv/bin/python"), "-B", "-m",
        "lottolab.interfaces.cli.replay_backfill",
    ]
    source_order = [
        "legacy_biglotto__covering_strategy_research__214ecc206fc9__source_order_v1",
        "legacy_biglotto__backtest_sum_constraint__acb3b118300d__source_order_v1",
    ]
    expected_arguments: list[str] = [
        "--lottery-type", "BIG_LOTTO",
        "--source-database", str(source_database),
        "--database", str(stage),
    ]
    for strategy_id in source_order:
        expected_arguments.extend(("--strategy-id", strategy_id))
    expected_arguments.extend((
        "--start-date", start_date,
        "--end-date", end_date,
        "--read-mode", "experiment",
        "--batch-size", "250",
    ))
    if command != [*prefix, *expected_arguments]:
        raise ValueError("DIRECT_WORK_EXIT_COMMAND_MISMATCH")

    try:
        log_lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
        final_line = next(line.strip() for line in reversed(log_lines) if line.strip())
        summary = _json_object(json.loads(final_line))
    except (OSError, StopIteration, json.JSONDecodeError) as exc:
        raise ValueError("DIRECT_WORK_EXIT_LOG_SUMMARY_INVALID") from exc
    status_counts = _json_object(summary.get("status_counts")) if summary else None
    newly_calculated = summary.get("newly_calculated_count") if summary else None
    existing_skipped = summary.get("existing_skipped_count") if summary else None
    if (
        summary is None
        or summary.get("run_id") != run_id
        or summary.get("status") != "FINISHED_WITH_GAPS"
        or type(summary.get("expected_cells")) is not int
        or summary.get("expected_cells") != progress.expected_cells
        or type(summary.get("processed_cells")) is not int
        or summary.get("processed_cells") != progress.expected_cells
        or type(summary.get("pending_cells")) is not int
        or summary.get("pending_cells") != 0
        or type(summary.get("failed_count")) is not int
        or summary.get("failed_count") != 0
        or type(newly_calculated) is not int
        or type(existing_skipped) is not int
        or newly_calculated + existing_skipped != progress.expected_cells
        or status_counts is None
        or status_counts.get("COMPLETE") != sum(item.complete for item in progress.strategies)
        or status_counts.get("NOT_ELIGIBLE") != sum(item.warmup for item in progress.strategies)
        or not any(item.warmup for item in progress.strategies)
        or not progress.complete
        or any(item.reasons for item in progress.strategies)
    ):
        raise ValueError("DIRECT_WORK_EXIT_NOT_EXPLAINED_BY_LEADING_WARMUP")
    stats = (script_path.stat(), log_path.stat(), rc_path.stat(), manifest_path.stat())
    if not (
        stats[0].st_mtime_ns <= stats[1].st_mtime_ns
        <= stats[2].st_mtime_ns <= stats[3].st_mtime_ns
    ):
        raise ValueError("DIRECT_WORK_EXIT_EVIDENCE_ORDER_MISMATCH")
    evidence_digest = hashlib.sha256(
        f"{script_hash}\0{rc_hash}".encode("ascii")
    ).hexdigest()
    return "EXPECTED_LEADING_WARMUP_EXIT", evidence_digest, log_hash


def _formal_token(root: Path) -> tuple[int, int, int, int] | None:
    try:
        registry = project_database_environment({})
        raw = registry.get("LOTTOLAB_REPLAY_BACKFILL_DB")
        if not raw:
            return None
        stat = Path(raw).stat()
        return stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns
    except (OSError, ValueError):
        return None


def evaluate_stage(
    database: Path,
    *,
    expected_full_ranked: int,
    lottery_type: str = "BIG_LOTTO",
    main_root: Path | None = None,
    work_exit_code: int | None = None,
    worker_evidence: Path | None = None,
    direct_worker_script: Path | None = None,
    runner: CommandRunner = _default_runner,
    head_reader: HeadReader = _git_heads,
    formal_token_reader: Callable[[Path], tuple[int, int, int, int] | None] = _formal_token,
) -> AcceptanceResult:
    progress = inspect_stage(database, lottery_type=lottery_type)
    reasons = list(progress.reasons)
    if progress.inspection_limit_exceeded:
        return AcceptanceResult(
            "BLOCKED", tuple(dict.fromkeys(reasons)), progress,
            work_exit_code=work_exit_code,
        )
    if progress.database_error:
        return AcceptanceResult(
            "BLOCKED", tuple(dict.fromkeys(reasons)), progress,
            work_exit_code=work_exit_code,
        )
    if not progress.complete:
        return AcceptanceResult(
            "IN_PROGRESS", tuple(dict.fromkeys(reasons)), progress,
            work_exit_code=work_exit_code,
        )
    if len(progress.strategies) != expected_full_ranked:
        return AcceptanceResult(
            "BLOCKED", ("EXPECTED_STRATEGY_COUNT_MISMATCH",), progress,
            work_exit_code=work_exit_code,
        )
    if work_exit_code is None:
        return AcceptanceResult("BLOCKED", ("WORK_EXIT_CODE_UNKNOWN",), progress)
    if type(work_exit_code) is not int or work_exit_code not in {0, 2}:
        return AcceptanceResult(
            "BLOCKED", ("WORK_EXIT_CODE_NOT_ZERO",), progress,
            work_exit_code=work_exit_code,
        )

    stage = Path(progress.path)
    stage_token = progress.sha256
    exit_classification: str | None = None
    evidence_token: str | None = None
    log_token: str | None = None
    try:
        selected_main_root = main_root or _main_checkout_root()
        _manifest_path, manifest_before, manifest_task_id = _manifest_token(
            stage, stage_token
        )
        if work_exit_code == 2:
            if worker_evidence is not None and direct_worker_script is not None:
                raise ValueError("WORK_EXIT_EVIDENCE_AMBIGUOUS")
            if direct_worker_script is not None:
                exit_classification, evidence_token, log_token = (
                    _direct_replay_warmup_evidence(
                        direct_worker_script,
                        stage=stage,
                        main_root=selected_main_root,
                        manifest_path=_manifest_path,
                        manifest_task_id=manifest_task_id,
                        stage_sha256=stage_token,
                        progress=progress,
                        work_exit_code=work_exit_code,
                    )
                )
            else:
                exit_classification, evidence_token, log_token = _warmup_exit_evidence(
                    worker_evidence,
                    stage=stage,
                    main_root=selected_main_root,
                    manifest_task_id=manifest_task_id,
                    stage_sha256=stage_token,
                    progress=progress,
                    work_exit_code=work_exit_code,
                )
        else:
            exit_classification = "EXIT_ZERO"
        heads_before = head_reader(selected_main_root)
        if not heads_before[0] or heads_before[0] != heads_before[1]:
            return AcceptanceResult(
                "BLOCKED", ("MAIN_NOT_AT_ORIGIN_MAIN",), progress,
                work_exit_code=work_exit_code,
                work_exit_classification=exit_classification,
            )
        formal_before = formal_token_reader(selected_main_root)
        if formal_before is None:
            return AcceptanceResult(
                "BLOCKED", ("FORMAL_DATABASE_UNVERIFIED",), progress,
                work_exit_code=work_exit_code,
                work_exit_classification=exit_classification,
            )
        python = selected_main_root / ".venv/bin/python"
        rerun_tool = selected_main_root / "tools/msa_stage_rerun_check.py"
        rank_tool = selected_main_root / "tools/msa_stage_rank_preview.py"
        merge_tool = selected_main_root / "tools/msa_merge.py"
        rerun = runner(
            [str(python), str(rerun_tool), "--json", str(stage)], selected_main_root
        )
        rerun_payload = _json_output(rerun.stdout)
        if rerun.returncode != 0 or rerun_payload is None:
            return AcceptanceResult(
                "BLOCKED", ("RERUN_CHECK_NOT_PASS",), progress,
                work_exit_code=work_exit_code,
                work_exit_classification=exit_classification,
            )
        summary = _json_object(rerun_payload.get("summary")) or {}
        if (
            summary.get("no_rerun") != expected_full_ranked
            or summary.get("rerun") != 0
            or summary.get("unknown") != 0
            or rerun_payload.get("exit_code") != 0
        ):
            return AcceptanceResult(
                "BLOCKED", ("RERUN_CHECK_NOT_PASS",), progress,
                rerun_summary=dict(summary),
                work_exit_code=work_exit_code,
                work_exit_classification=exit_classification,
            )

        rank = runner(
            [
                str(python), str(rank_tool), "--json", "--compare-official",
                "--expect-full-ranked", str(expected_full_ranked), str(stage),
            ],
            selected_main_root,
        )
        rank_payload = _json_output(rank.stdout)
        if rank.returncode != 0 or rank_payload is None:
            return AcceptanceResult(
                "BLOCKED", ("RANK_PREVIEW_NOT_PASS",), progress,
                rerun_summary=dict(summary),
                work_exit_code=work_exit_code,
                work_exit_classification=exit_classification,
            )
        databases = _json_list(rank_payload.get("databases")) or []
        comparison = _json_object(rank_payload.get("comparison")) or {}
        counts = _json_object(comparison.get("counts")) or {}
        parsed_counts: dict[str, int | None] = {}
        for key in ("ADDED", "KEPT", "LOST", "UNDETERMINED"):
            value = counts.get(key)
            parsed_counts[key] = value if type(value) is int and value >= 0 else None
        full_ranked = False
        if len(databases) == 1:
            first = _json_object(databases[0])
            lotteries_raw = first.get("lotteries") if first is not None else None
            lotteries = _json_list(lotteries_raw) or []
            strategy_records: list[dict[str, object]] = []
            for lottery in lotteries:
                lottery_object = _json_object(lottery)
                if lottery_object is None or lottery_object.get("lottery_type") != lottery_type:
                    continue
                raw_strategies = _json_list(lottery_object.get("strategies")) or []
                for strategy in raw_strategies:
                    strategy_object = _json_object(strategy)
                    if strategy_object is not None:
                        strategy_records.append(strategy_object)
            full_ranked = len(strategy_records) == expected_full_ranked and all(
                (
                    (_json_object(strategy.get("windows")) or {}).get("FULL") is not None
                    and (
                        _json_object(
                            (_json_object(strategy.get("windows")) or {}).get("FULL")
                        )
                        or {}
                    ).get("has_rank")
                    is True
                )
                for strategy in strategy_records
            )
        if (
            rank_payload.get("assertion_passed") is not True
            or not full_ranked
            or any(value is None for value in parsed_counts.values())
            or parsed_counts["LOST"] != 0
            or parsed_counts["UNDETERMINED"] != 0
            or (parsed_counts["KEPT"] or 0) + (parsed_counts["ADDED"] or 0)
            != expected_full_ranked
        ):
            return AcceptanceResult(
                "BLOCKED", ("RANK_OR_COMPARISON_NOT_PASS",), progress,
                rerun_summary=dict(summary),
                rank_summary=str(rank_payload.get("summary", "UNKNOWN")),
                comparison={
                    key: value for key, value in parsed_counts.items()
                    if type(value) is int
                },
                work_exit_code=work_exit_code,
                work_exit_classification=exit_classification,
            )

        ordinary = runner(
            [str(python), str(merge_tool), "--source", str(stage), "--check"],
            selected_main_root,
        )
        takeover = False
        final = ordinary
        if _only_activated_holds(ordinary):
            final = runner(
                [
                    str(python), str(merge_tool), "--source", str(stage),
                    "--take-over-lineage", "--check",
                ],
                selected_main_root,
            )
            takeover = True
        if final.returncode != 0 or "Preflight: ready" not in final.stdout:
            return AcceptanceResult(
                "BLOCKED", ("MERGE_PREFLIGHT_NOT_PASS",), progress,
                rerun_summary=dict(summary),
                rank_summary=str(rank_payload.get("summary", "UNKNOWN")),
                comparison={
                    key: value for key, value in parsed_counts.items()
                    if type(value) is int
                },
                preflight="BLOCKED",
                work_exit_code=work_exit_code,
                work_exit_classification=exit_classification,
            )

        after_progress = inspect_stage(stage, lottery_type=lottery_type)
        _manifest_after_path, manifest_after, task_id_after = _manifest_token(
            stage, stage_token
        )
        heads_after = head_reader(selected_main_root)
        formal_after = formal_token_reader(selected_main_root)
        evidence_after: str | None = None
        log_after: str | None = None
        if work_exit_code == 2:
            if direct_worker_script is not None:
                _classification_after, evidence_after, log_after = (
                    _direct_replay_warmup_evidence(
                        direct_worker_script,
                        stage=stage,
                        main_root=selected_main_root,
                        manifest_path=_manifest_after_path,
                        manifest_task_id=task_id_after,
                        stage_sha256=stage_token,
                        progress=after_progress,
                        work_exit_code=work_exit_code,
                    )
                )
            else:
                _classification_after, evidence_after, log_after = _warmup_exit_evidence(
                    worker_evidence,
                    stage=stage,
                    main_root=selected_main_root,
                    manifest_task_id=task_id_after,
                    stage_sha256=stage_token,
                    progress=after_progress,
                    work_exit_code=work_exit_code,
                )
        if (
            after_progress.sha256 != stage_token
            or manifest_after != manifest_before
            or task_id_after != manifest_task_id
            or evidence_after != evidence_token
            or log_after != log_token
            or after_progress.reasons
            or heads_after != heads_before
            or formal_after != formal_before
        ):
            return AcceptanceResult(
                "BLOCKED", ("IDENTITY_CHANGED_DURING_ACCEPTANCE",), progress,
                rerun_summary=dict(summary),
                rank_summary=str(rank_payload.get("summary", "UNKNOWN")),
                comparison={
                    key: value for key, value in parsed_counts.items()
                    if type(value) is int
                },
                preflight="READY_BUT_STALE",
                work_exit_code=work_exit_code,
                work_exit_classification=exit_classification,
            )
        command = _owner_command(
            final.stdout, stage, takeover=takeover, main_root=selected_main_root
        )
        if command is None:
            return AcceptanceResult(
                "BLOCKED", ("OWNER_COMMAND_UNVERIFIED",), progress,
                rerun_summary=dict(summary),
                rank_summary=str(rank_payload.get("summary", "UNKNOWN")),
                comparison={
                    key: value for key, value in parsed_counts.items()
                    if type(value) is int
                },
                preflight="READY",
                work_exit_code=work_exit_code,
                work_exit_classification=exit_classification,
            )
        return AcceptanceResult(
            "READY_FOR_OWNER", (), progress,
            rerun_summary=dict(summary),
            rank_summary=str(rank_payload.get("summary", "UNKNOWN")),
            comparison={
                key: value for key, value in parsed_counts.items()
                if type(value) is int
            },
            preflight="READY", owner_command=command,
            manifest_sha256=manifest_before,
            work_exit_code=work_exit_code,
            work_exit_classification=exit_classification,
        )
    except ValueError as exc:
        reason = str(exc) if str(exc) else "ACCEPTANCE_CHECK_ERROR"
        return AcceptanceResult(
            "BLOCKED", (reason,), progress,
            work_exit_code=work_exit_code,
            work_exit_classification=exit_classification,
        )
    except (OSError, RuntimeError, subprocess.SubprocessError, TypeError):
        return AcceptanceResult(
            "BLOCKED", ("ACCEPTANCE_CHECK_ERROR",), progress,
            work_exit_code=work_exit_code,
        )


def _report(result: AcceptanceResult) -> dict[str, object]:
    payload: dict[str, object] = asdict(result)
    payload["progress"] = asdict(result.progress)
    payload["status"] = result.status
    return json.loads(json.dumps(payload, ensure_ascii=False))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("database", type=Path)
    parser.add_argument("--lottery", default="BIG_LOTTO", choices=("BIG_LOTTO",))
    parser.add_argument("--expect-full-ranked", required=True, type=int)
    parser.add_argument("--work-exit-code", type=int)
    evidence_group = parser.add_mutually_exclusive_group()
    evidence_group.add_argument("--worker-evidence", type=Path)
    evidence_group.add_argument("--direct-worker-script", type=Path)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if args.expect_full_ranked < 0:
        parser.error("--expect-full-ranked must be non-negative")
    result = evaluate_stage(
        args.database,
        expected_full_ranked=args.expect_full_ranked,
        lottery_type=args.lottery,
        work_exit_code=args.work_exit_code,
        worker_evidence=args.worker_evidence,
        direct_worker_script=args.direct_worker_script,
    )
    report = _report(result)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, separators=(",", ":")))
    else:
        print(f"STATUS {result.status}")
        print(
            f"WORK_EXIT_CODE {result.work_exit_code} | "
            f"classification {result.work_exit_classification or 'UNVERIFIED'} | "
            f"TARGETS {result.progress.target_count} | "
            f"expected cells {result.progress.expected_cells}"
        )
        for strategy in result.progress.strategies:
            print(
                f"{strategy.strategy_id} {strategy.strategy_version}: "
                f"complete={strategy.complete} warmup={strategy.warmup} "
                f"missing={strategy.missing} failed={strategy.failed} "
                f"pending={strategy.pending} tickets={strategy.ticket_counts}"
            )
        print("REASONS " + (", ".join(result.reasons) or "none"))
        if result.owner_command:
            print("OWNER_COMMAND " + result.owner_command)
    return 0 if result.status == "READY_FOR_OWNER" else 2


if __name__ == "__main__":
    raise SystemExit(main())
