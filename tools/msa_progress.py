#!/usr/bin/env python3
# ruff: noqa: RUF001  (Traditional Chinese output uses full-width punctuation)
"""Report catalog, replay activation, and pending-import progress."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import mmap
import os
import resource
import sqlite3
import subprocess
import sys
import tempfile
import time
from array import array
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lottolab.application.holdout.promotion import (
    DrawReadMode,
    build_selection_bound_projection,
    draw_upper_bound,
    load_selection_ends,
)
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.replay_official_ranking import (
    aggregate_ranking,
    ranking_exclusion_reason,
)
from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory
from lottolab.application.strategy_source_parity import (
    BLOCKING_CONCLUSIONS,
    CONCLUSIONS,
    StrategySourceParityError,
    load_strategy_source_parity,
)
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.persistence.project_database_paths import (
    project_database_environment,
)
from lottolab.infrastructure.persistence.replay_backfill_store import SQLiteBackfillStore
from tools.msa_stage_full_rank import RankCacheSession, StageRank

Identity = tuple[str, str, str]
LOTTERY_ORDER = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
EXCLUSION_POLICY_SCHEMA = "msa-ranking-coverage-exclusions/1"
INCOMPLETE_CELL_STATUSES = frozenset({"FAILED", "MISSING", "PARTIAL"})
_FORMAL_COUNT_CACHE_VERSION = 4
BOUNDED_CELL_ROWIDS_SQL = (
    "SELECT rowid{coverage_columns} FROM replay_backfill_cells{index_hint} "
    "WHERE lottery_type=? AND CAST(target_draw_id AS INTEGER) <= ?"
)
RUN_CELL_ROWIDS_SQL = (
    "SELECT rc.run_id,c.rowid FROM replay_backfill_run_cells AS rc "
    "LEFT JOIN replay_backfill_cells AS c USING(cell_identity)"
)
_SOURCE_SUFFIXES = (
    "__source_order_v1",
    "__source_parity_v1",
    "__source_v1",
    "__source_fft_v1",
    "_sourcefix",
)


class ProgressError(RuntimeError):
    """A required progress input is missing or unsafe to use."""


class ImportInProgressError(ProgressError):
    """The formal replay database is leased for import."""


@dataclass(frozen=True, slots=True)
class StageSummary:
    path: Path
    status: str
    run_ids: frozenset[str]
    identities: frozenset[Identity]
    identities_by_run: Mapping[str, frozenset[Identity]]
    issues: tuple[str, ...] = ()
    created_at: str = ""
    source_path: Path | None = None


@dataclass(frozen=True, slots=True)
class FormalInventory:
    """One read-only view of activation and imported run-level identities."""

    activated: set[Identity]
    imported_run_ids: set[str]
    imported_identities_by_run: Mapping[str, frozenset[Identity]]
    partial_run_ids: set[str]
    unknown_run_ids: set[str]
    database_stat: tuple[int, int, int, int]


def resolve_origin_main(repo_root: Path) -> str:
    """Resolve the strategy source revision from this worktree's origin/main ref."""
    result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "rev-parse",
            "--verify",
            "refs/remotes/origin/main^{commit}",
        ],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "origin/main is unavailable"
        raise ProgressError(detail)
    revision = result.stdout.strip()
    if not revision:
        raise ProgressError("origin/main resolved to an empty revision")
    return revision


def resolve_main_checkout_root(repo_root: Path) -> Path:
    """Return the shared main checkout root for this repository worktree."""
    result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "rev-parse",
            "--path-format=absolute",
            "--git-common-dir",
        ],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode != 0:
        detail = result.stderr.strip() or "cannot locate the shared Git directory"
        raise ProgressError(detail)
    common_dir = Path(result.stdout.strip()).resolve()
    main_root = common_dir.parent
    if not (main_root / "data" / "databases").is_dir():
        raise ProgressError(f"主 checkout 資料目錄不存在：{main_root / 'data' / 'databases'}")
    return main_root


def ensure_source_matches_origin_main(repo_root: Path, main_commit: str) -> None:
    """Refuse to count until this checkout contains the latest origin/main commit."""
    result = subprocess.run(
        [
            "git",
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "merge-base",
            "--is-ancestor",
            main_commit,
            "HEAD",
        ],
        cwd=repo_root,
        check=False,
        capture_output=True,
        text=True,
    )
    if result.returncode == 1:
        raise ProgressError(
            "目前 checkout 尚未包含最新 origin/main；"
            "請先更新到列出的提交後重跑。"
        )
    if result.returncode != 0:
        detail = result.stderr.strip() or f"git diff exited {result.returncode}"
        raise ProgressError(f"無法確認策略來源是否等於 origin/main：{detail}")


def executable_identities() -> set[Identity]:
    """Return identities with an executable native binding in the strategy source."""
    identities: set[Identity] = set()
    for lottery_type in LotteryType:
        bindings, accounts = native_strategy_inventory(
            lottery_type,
            include_explicit_k5_research=True,
        )
        for binding in bindings:
            strategy = binding.strategy
            account = accounts.get(strategy.strategy_id)
            if account is not None and account.get("status") == "EXECUTABLE":
                identities.add(
                    (lottery_type.value, strategy.strategy_id, strategy.strategy_version)
                )
    return identities


def load_exclusions(path: Path) -> tuple[set[Identity], int]:
    """Read exact policy identities and return the raw policy row count."""
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ProgressError(f"無法讀取排除清單：{path}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ProgressError("排除清單格式錯誤：根節點必須是物件")
    document = cast(dict[str, object], raw)
    if document.get("schema") != EXCLUSION_POLICY_SCHEMA:
        raise ProgressError("排除清單格式錯誤：schema 不符")
    entries = document.get("exclusions")
    if not isinstance(entries, list):
        raise ProgressError("排除清單格式錯誤：exclusions 必須是陣列")
    identities: set[Identity] = set()
    for index, value in enumerate(cast(list[object], entries)):
        if not isinstance(value, dict):
            raise ProgressError(f"排除清單第 {index + 1} 筆格式錯誤")
        row = cast(dict[str, object], value)
        lottery = row.get("lottery_type")
        strategy_id = row.get("strategy_id")
        strategy_version = row.get("strategy_version")
        if (
            lottery not in LOTTERY_ORDER
            or not isinstance(strategy_id, str)
            or not strategy_id.strip()
            or not isinstance(strategy_version, str)
            or not strategy_version.strip()
        ):
            raise ProgressError(f"排除清單第 {index + 1} 筆缺少有效策略身分")
        identity = (cast(str, lottery), strategy_id, strategy_version)
        if identity in identities:
            raise ProgressError(f"排除清單有重複身分：{identity[1]}")
        identities.add(identity)
    return identities, len(cast(list[object], entries))


def load_source_statuses(path: Path) -> dict[Identity, str]:
    """Load validated per-version parity conclusions without assuming missing means SAME."""
    try:
        registry = load_strategy_source_parity(path)
    except (OSError, StrategySourceParityError) as exc:
        raise ProgressError(f"無法讀取原始來源對票清單：{path}: {exc}") from exc
    return {key: value.conclusion for key, value in registry.entries.items()}


def is_task_owned_formal_clone(database: Path, source_database: Path) -> bool:
    """Accept a clone only when its guard sidecar binds it to this run and source."""
    task_code = os.environ.get("MSA_TASK_CODE", "").strip()
    main_root = resolve_main_checkout_root(Path(__file__).resolve().parents[1])
    scratch_root = main_root / ".task-data" / "_scratch"
    resolved = database.resolve()
    if not task_code or not resolved.is_relative_to(scratch_root.resolve()):
        return False
    sidecar = Path(f"{resolved}.holder.json")
    try:
        sidecar_stat = sidecar.lstat()
        if not sidecar.is_file() or sidecar.is_symlink():
            return False
        raw = json.loads(sidecar.read_text(encoding="utf-8"))
        clone_size = resolved.stat().st_size
        source_size = source_database.resolve(strict=True).stat().st_size
    except (OSError, UnicodeError, json.JSONDecodeError):
        return False
    if sidecar_stat.st_size <= 0 or not isinstance(raw, dict):
        return False
    value = cast(dict[str, object], raw)
    return (
        value.get("holder") == task_code
        and value.get("source_path") == str(source_database.resolve())
        and value.get("source_size_bytes") == source_size == clone_size
    )


def read_official_full_ranked_identities(
    database: Path,
    *,
    main_commit: str,
) -> dict[str, object] | None:
    """Read selection-bounded FULL ranking identities through the official store."""
    configured = project_database_environment({}).get("LOTTOLAB_REPLAY_BACKFILL_DB")
    selected = project_database_environment(os.environ).get("LOTTOLAB_REPLAY_BACKFILL_DB")
    if configured is None or selected is None or Path(selected).resolve() != database.resolve():
        return None
    source_database = Path(configured).resolve()
    if database.resolve() != source_database and not is_task_owned_formal_clone(
        database, source_database
    ):
        return None
    metadata = database.stat()
    before = (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns)
    selection_ends = load_selection_ends()
    inventory = load_replay_strategy_inventory().items
    ranked: set[Identity] = set()
    endpoints: dict[str, str] = {}
    ranking_seconds_by_lottery: dict[str, float] = {}
    process_started = time.perf_counter()
    memory_before_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)
    store = SQLiteBackfillStore(
        database,
        read_only=True,
        ranking_read_mode=DrawReadMode.EXPERIMENT,
    )
    for lottery in LOTTERY_ORDER:
        lottery_started = time.perf_counter()
        selection_end = selection_ends.get(lottery)
        if selection_end is None:
            return None
        projection = build_selection_bound_projection(
            lottery_type=lottery,
            selection_end_draw_id=selection_end,
        )
        names = {
            (item.strategy_id, item.strategy_version or ""): item.display_name
            for item in inventory
            if item.lottery_type.value == lottery
        }
        with store.official_ranking_snapshot(
            lottery,
            "FULL",
            selection_projection=projection,
        ) as (targets, cells, lineage_resolutions):
            rows = aggregate_ranking(
                lottery,
                "FULL",
                targets,
                cells,
                names,
                lineage_resolutions=lineage_resolutions,
            )
            for row in rows:
                exclusion_reason = ranking_exclusion_reason(row)
                if (
                    exclusion_reason is not None
                    and exclusion_reason != "CONFIRMED_FUTURE_PARAMETERS"
                ):
                    continue
                strategy_id = row.get("strategy_id")
                strategy_version = row.get("strategy_version")
                if isinstance(strategy_id, str) and isinstance(strategy_version, str):
                    ranked.add((lottery, strategy_id, strategy_version))
            target_ids = [
                value
                for target in targets
                if isinstance(value := target.get("target_draw_id"), str)
            ]
            if target_ids:
                endpoints[lottery] = max(target_ids, key=lambda item: (len(item), item))
        ranking_seconds_by_lottery[lottery] = round(time.perf_counter() - lottery_started, 3)
    after_metadata = database.stat()
    after = (
        after_metadata.st_dev,
        after_metadata.st_ino,
        after_metadata.st_size,
        after_metadata.st_mtime_ns,
    )
    if before != after:
        raise ProgressError("正式回放庫在排行快照讀取期間有變動；本次排行作廢。")
    memory_after_mib = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / (1024 * 1024)
    normalized_identities = json.loads(
        json.dumps([list(identity) for identity in sorted(ranked)])
    )
    identity_sha256 = hashlib.sha256(
        json.dumps(
            normalized_identities,
            ensure_ascii=False,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return {
        "selection_bounded_ranked_identities": normalized_identities,
        "identity_sha256": identity_sha256,
        "window": "FULL",
        "database": str(database.resolve()),
        "main_commit": main_commit,
        "read_mode": "EXPERIMENT_SELECTION_BOUNDED",
        "selection_end_by_lottery": selection_ends,
        "last_target_by_lottery": endpoints,
        "ranking_seconds_by_lottery": ranking_seconds_by_lottery,
        "ranking_elapsed_seconds": round(time.perf_counter() - process_started, 3),
        "peak_rss_before_mib": round(memory_before_mib, 1),
        "peak_rss_after_mib": round(memory_after_mib, 1),
        "peak_rss_delta_mib": round(max(0.0, memory_after_mib - memory_before_mib), 1),
        "database_file_stat": list(before),
        "lineage_verified": True,
        "ui_comparable": False,
        "ui_comparability_reason": (
            "正式 UI FULL 使用 STANDARD；本次為遵守挑選期界線而使用 selection-bounded EXPERIMENT。"
        ),
    }


def read_formal_inventory(
    database: Path,
    lease_path: Path,
    selection_ends: Mapping[str, str],
    *,
    cache_root: Path | None = None,
) -> FormalInventory:
    """Read import state using target and cell counts bounded by selection end."""
    if lease_path.exists():
        raise ImportInProgressError(
            f"正式庫目前正在匯入（租約存在：{lease_path}）；未讀取正式庫，請稍後重跑。"
        )
    try:
        metadata = database.stat()
    except OSError as exc:
        raise ProgressError(f"正式回放庫不存在或無法讀取：{database}: {exc}") from exc
    before = (metadata.st_dev, metadata.st_ino, metadata.st_size, metadata.st_mtime_ns)
    uri = database.resolve().as_uri() + "?mode=ro"
    connection: sqlite3.Connection | None = None
    try:
        connection = sqlite3.connect(uri, uri=True, timeout=1.0)
        connection.execute("PRAGMA query_only=ON")
        # Each run looks its cells up across the whole identity index (about 200 MB).
        # With SQLite's default 2 MB cache that index is read from disk again per run.
        connection.execute("PRAGMA cache_size=-262144")
        tables = {
            str(row[0])
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        required = {
            "replay_backfill_execution_lineage",
            "replay_backfill_runs",
            "replay_backfill_targets",
            "replay_backfill_strategy_inventory",
            "replay_backfill_cells",
            "replay_backfill_run_cells",
        }
        if not required.issubset(tables):
            raise ProgressError("正式回放庫缺少啟用沿革或回放紀錄表")
        activated = {
            (str(lottery), str(strategy_id), str(strategy_version))
            for lottery, strategy_id, strategy_version in connection.execute(
                "SELECT DISTINCT lottery_type,strategy_id,strategy_version "
                "FROM replay_backfill_execution_lineage "
                "WHERE decision_type='ACTIVATE'"
            )
        }
        if set(selection_ends) != set(LOTTERY_ORDER):
            raise ProgressError("挑選期界線不完整，無法限制正式庫匯入統計")
        expected_cells_by_run: dict[str, int] = {}
        lottery_by_run: dict[str, str] = {}
        actual_cells_by_run: dict[str, int] = {}
        unknown_run_ids: set[str] = set()
        for lottery in LOTTERY_ORDER:
            try:
                configured_end = int(selection_ends[lottery])
            except (KeyError, TypeError, ValueError) as exc:
                raise ProgressError(f"{lottery} 挑選期界線無效") from exc
            upper_bound = draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
            if upper_bound is None or upper_bound <= 0 or upper_bound != configured_end:
                raise ProgressError(f"{lottery} 挑選期界線無效")
            # One scan both counts the targets and checks their draw identifiers.
            target_counts: dict[str, int] = {}
            for raw_run_id, target_draw_id in connection.execute(
                "SELECT run_id,target_draw_id FROM replay_backfill_targets "
                "WHERE lottery_type=? AND CAST(target_draw_id AS INTEGER) <= ?",
                (lottery, upper_bound),
            ):
                target_run_id = str(raw_run_id)
                target_counts[target_run_id] = target_counts.get(target_run_id, 0) + 1
                if not str(target_draw_id).isdigit():
                    unknown_run_ids.add(target_run_id)
            strategy_counts = {
                str(run_id): int(strategy_count)
                for run_id, strategy_count in connection.execute(
                    "SELECT run_id,COUNT(*) FROM replay_backfill_strategy_inventory "
                    "WHERE lottery_type=? GROUP BY run_id",
                    (lottery,),
                )
            }
            for run_id, target_count in target_counts.items():
                strategy_count = strategy_counts.get(run_id, 0)
                if target_count <= 0 or strategy_count <= 0:
                    unknown_run_ids.add(run_id)
                    continue
                if run_id in expected_cells_by_run:
                    unknown_run_ids.add(run_id)
                    continue
                expected_cells_by_run[run_id] = target_count * strategy_count
                lottery_by_run[run_id] = lottery
        actual_counts = read_bounded_cell_counts(
            connection,
            before,
            selection_ends,
            lottery_by_run,
            cache_root,
            unknown_run_ids=unknown_run_ids,
        )
        for _lottery, counts in actual_counts.items():
            for run_id, cell_count in counts.items():
                run_key = str(run_id)
                if run_key in actual_cells_by_run:
                    unknown_run_ids.add(run_key)
                else:
                    actual_cells_by_run[run_key] = int(cell_count)
        unknown_run_ids.update(set(actual_cells_by_run) - set(expected_cells_by_run))
        unknown_run_ids.update(
            run_id
            for run_id, actual_count in actual_cells_by_run.items()
            if actual_count > expected_cells_by_run.get(run_id, 0)
        )
        scoped_run_ids = set(expected_cells_by_run) - unknown_run_ids
        imported_run_ids = scoped_run_ids
        partial_run_ids = {
            run_id
            for run_id in scoped_run_ids
            if actual_cells_by_run.get(run_id, 0) != expected_cells_by_run[run_id]
        }
        imported_identities_by_run: dict[str, set[Identity]] = {}
        for lottery in LOTTERY_ORDER:
            upper_bound = draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
            if upper_bound is None:
                raise ProgressError(f"{lottery} 挑選期界線無效")
            for run_id, scoped_lottery, strategy_id, strategy_version in connection.execute(
                "SELECT DISTINCT i.run_id,i.lottery_type,i.strategy_id,i.strategy_version "
                "FROM replay_backfill_strategy_inventory AS i "
                "WHERE i.lottery_type=? AND EXISTS ("
                "SELECT 1 FROM replay_backfill_targets AS t "
                "WHERE t.run_id=i.run_id AND t.lottery_type=i.lottery_type "
                "AND CAST(t.target_draw_id AS INTEGER) <= ?) ",
                (lottery, upper_bound),
            ):
                run_key = str(run_id)
                if run_key not in scoped_run_ids:
                    continue
                imported_identities_by_run.setdefault(run_key, set()).add(
                    (str(scoped_lottery), str(strategy_id), str(strategy_version))
                )
    except (OSError, sqlite3.Error) as exc:
        raise ProgressError(f"無法唯讀查詢正式回放庫：{exc}") from exc
    finally:
        if connection is not None:
            connection.close()
    if lease_path.exists():
        raise ImportInProgressError(
            f"正式庫匯入租約在讀取期間出現（{lease_path}）；本次結果作廢，請重跑。"
        )
    try:
        after_stat = database.stat()
    except OSError as exc:
        raise ProgressError(f"正式回放庫讀取後無法確認檔案狀態：{exc}") from exc
    after = (after_stat.st_dev, after_stat.st_ino, after_stat.st_size, after_stat.st_mtime_ns)
    if before != after:
        raise ProgressError("正式回放庫在唯讀檢查期間有變動；本次結果作廢，請重跑。")
    return FormalInventory(
        activated=activated,
        imported_run_ids=imported_run_ids,
        imported_identities_by_run={
            run_id: frozenset(identities)
            for run_id, identities in imported_identities_by_run.items()
        },
        partial_run_ids=partial_run_ids,
        unknown_run_ids=unknown_run_ids,
        database_stat=before,
    )


def read_bounded_cell_counts(
    connection: sqlite3.Connection,
    database_stat: tuple[int, int, int, int],
    selection_ends: Mapping[str, str],
    lottery_by_run: Mapping[str, str],
    cache_root: Path | None,
    *,
    unknown_run_ids: set[str] | None = None,
) -> dict[str, dict[str, int]]:
    """Mark bounded cell rowids, then count linked rows in one run-cell scan."""
    key_data = {
        "cache_version": _FORMAL_COUNT_CACHE_VERSION,
        "database_stat": list(database_stat),
        "selection_ends": dict(selection_ends),
    }
    cache_key = hashlib.sha256(
        json.dumps(key_data, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    cache_path = cache_root / "msa-progress-formal-counts.json" if cache_root else None
    lock_path = cache_root / "msa-progress-formal-counts.lock" if cache_root else None
    if cache_root is not None:
        cache_root.mkdir(parents=True, exist_ok=True)
    lock_stream = lock_path.open("a+b") if lock_path is not None else None
    try:
        if lock_stream is not None:
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_EX)
        if cache_path is not None:
            try:
                raw: object = json.loads(cache_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    cache_document = cast(dict[str, object], raw)
                    raw_counts = cache_document.get("counts")
                    if cache_document.get("key") == cache_key and isinstance(raw_counts, dict):
                        counts: dict[str, dict[str, int]] = {}
                        for lottery, raw_values in cast(dict[str, object], raw_counts).items():
                            if not isinstance(raw_values, dict):
                                raise ValueError("invalid cached count map")
                            count_values = cast(dict[str, object], raw_values)
                            parsed: dict[str, int] = {}
                            for run_id, count in count_values.items():
                                if not isinstance(count, (int, str)):
                                    raise ValueError("invalid cached count")
                                parsed_count = int(count)
                                if parsed_count < 0:
                                    raise ValueError("invalid cached count")
                                parsed[str(run_id)] = parsed_count
                            counts[str(lottery)] = parsed
                        if set(counts) == set(LOTTERY_ORDER):
                            if unknown_run_ids is not None:
                                raw_unknown = cache_document.get("unknown_run_ids", [])
                                if not isinstance(raw_unknown, list) or not all(
                                    isinstance(run_id, str)
                                    for run_id in cast(list[object], raw_unknown)
                                ):
                                    raise ValueError("invalid cached unknown run ids")
                                unknown_run_ids.update(cast(list[str], raw_unknown))
                            return counts
            except (OSError, UnicodeError, json.JSONDecodeError, TypeError, ValueError):
                pass
        indexes = {
            str(row[1])
            for row in connection.execute("PRAGMA index_list(replay_backfill_cells)")
        }
        index_hint = (
            " INDEXED BY replay_backfill_filter"
            if "replay_backfill_filter" in indexes
            else ""
        )
        maximum_rowid = cast(
            int,
            connection.execute(
                "SELECT COALESCE(MAX(rowid),0) FROM replay_backfill_cells"
            ).fetchone()[0],
        )
        bounded_lottery_by_rowid = bytearray(int(maximum_rowid) + 1)
        coverage_group_by_rowid = array("I", [0]) * (int(maximum_rowid) + 1)
        coverage_group_codes: dict[tuple[str, str], int] = {}
        cell_columns = {
            str(row[1]) for row in connection.execute("PRAGMA table_info(replay_backfill_cells)")
        }
        has_coverage_columns = {"strategy_id", "target_draw_id"}.issubset(cell_columns)
        coverage_columns = ",strategy_id,target_draw_id" if has_coverage_columns else ""
        lottery_codes = {lottery: index + 1 for index, lottery in enumerate(LOTTERY_ORDER)}
        for lottery in LOTTERY_ORDER:
            upper_bound = int(selection_ends[lottery])
            query = BOUNDED_CELL_ROWIDS_SQL.format(
                coverage_columns=coverage_columns,
                index_hint=index_hint,
            )
            for row in connection.execute(
                query,
                (lottery, upper_bound),
            ):
                rowid = row[0]
                rowid_index = cast(int, rowid)
                bounded_lottery_by_rowid[rowid_index] = lottery_codes[lottery]
                if has_coverage_columns:
                    coverage_identity = (str(row[1]), str(row[2]))
                    group_code = coverage_group_codes.setdefault(
                        coverage_identity, len(coverage_group_codes) + 1
                    )
                    coverage_group_by_rowid[rowid_index] = group_code
        counts: dict[str, dict[str, int]] = {lottery: {} for lottery in LOTTERY_ORDER}
        observed_lotteries_by_run: dict[str, set[str]] = {}
        observed_groups_by_run: dict[str, set[int]] = {}
        linked_rows = cast(Iterable[tuple[object, object]], connection.execute(RUN_CELL_ROWIDS_SQL))
        for raw_run_id, rowid in linked_rows:
            run_key = str(raw_run_id)
            if rowid is None:
                if unknown_run_ids is not None:
                    unknown_run_ids.add(run_key)
                continue
            rowid_index = cast(int, rowid)
            code = bounded_lottery_by_rowid[rowid_index]
            if code == 0:
                continue
            lottery = LOTTERY_ORDER[code - 1]
            observed_lotteries_by_run.setdefault(run_key, set()).add(lottery)
            group_code = coverage_group_by_rowid[rowid_index]
            groups = observed_groups_by_run.setdefault(run_key, set())
            if has_coverage_columns and group_code in groups and unknown_run_ids is not None:
                unknown_run_ids.add(run_key)
            groups.add(group_code)
            counts[lottery][run_key] = counts[lottery].get(run_key, 0) + 1
        if unknown_run_ids is not None:
            unknown_run_ids.update(
                run_id
                for run_id, lotteries in observed_lotteries_by_run.items()
                if len(lotteries) > 1
            )
            unknown_run_ids.update(
                run_id
                for lottery, lottery_counts in counts.items()
                for run_id in lottery_counts
                if run_id in lottery_by_run and lottery_by_run[run_id] != lottery
            )
        if cache_path is not None:
            serialized = json.loads(json.dumps(counts))
            cache_document = {
                "key": cache_key,
                "counts": serialized,
                "unknown_run_ids": sorted(unknown_run_ids or ()),
            }
            with tempfile.NamedTemporaryFile(
                mode="w", encoding="utf-8", dir=cache_root, delete=False
            ) as temporary:
                json.dump(cache_document, temporary, sort_keys=True, separators=(",", ":"))
                temp_name = temporary.name
            os.replace(temp_name, cache_path)
        return counts
    finally:
        if lock_stream is not None:
            fcntl.flock(lock_stream.fileno(), fcntl.LOCK_UN)
            lock_stream.close()


def _skip_json_value(text: str, position: int, decoder: json.JSONDecoder) -> int:
    """Validate one JSON value without materializing its arrays or objects."""
    length = len(text)
    while position < length and text[position].isspace():
        position += 1
    if position >= length:
        raise ValueError("unexpected end of JSON")
    first = text[position]
    if first == '"':
        _value, end = decoder.raw_decode(text, position)
        return end
    if first == "{":
        position += 1
        while True:
            while position < length and text[position].isspace():
                position += 1
            if position < length and text[position] == "}":
                return position + 1
            if position >= length or text[position] != '"':
                raise ValueError("object key is not a string")
            key, position = decoder.raw_decode(text, position)
            if not isinstance(key, str):
                raise ValueError("object key is not a string")
            while position < length and text[position].isspace():
                position += 1
            if position >= length or text[position] != ":":
                raise ValueError("object key is missing a colon")
            position = _skip_json_value(text, position + 1, decoder)
            while position < length and text[position].isspace():
                position += 1
            if position < length and text[position] == ",":
                position += 1
                while position < length and text[position].isspace():
                    position += 1
                if position >= length or text[position] == "}":
                    raise ValueError("object has a trailing comma")
                continue
            if position < length and text[position] == "}":
                return position + 1
            raise ValueError("object value is not followed by a comma or closing brace")
    if first == "[":
        position += 1
        while True:
            while position < length and text[position].isspace():
                position += 1
            if position < length and text[position] == "]":
                return position + 1
            position = _skip_json_value(text, position, decoder)
            while position < length and text[position].isspace():
                position += 1
            if position < length and text[position] == ",":
                position += 1
                while position < length and text[position].isspace():
                    position += 1
                if position >= length or text[position] == "]":
                    raise ValueError("array has a trailing comma")
                continue
            if position < length and text[position] == "]":
                return position + 1
            raise ValueError("array value is not followed by a comma or closing bracket")
    _value, end = decoder.raw_decode(text, position)
    if end == position:
        raise ValueError("invalid JSON scalar")
    return end


def _read_filtered_object_array(
    text: str,
    position: int,
    decoder: json.JSONDecoder,
    selected_names: set[str],
) -> tuple[list[object], int]:
    """Decode only selected object fields inside an array."""
    while position < len(text) and text[position].isspace():
        position += 1
    if position >= len(text) or text[position] != "[":
        raise ValueError("expected an array")
    position += 1
    values: list[object] = []
    while True:
        while position < len(text) and text[position].isspace():
            position += 1
        if position < len(text) and text[position] == "]":
            return values, position + 1
        if position >= len(text):
            raise ValueError("array is not closed")
        if text[position] == "{":
            value, position = _read_filtered_object(text, position, decoder, selected_names)
            values.append(value)
        else:
            position = _skip_json_value(text, position, decoder)
            values.append(None)
        while position < len(text) and text[position].isspace():
            position += 1
        if position < len(text) and text[position] == ",":
            position += 1
            while position < len(text) and text[position].isspace():
                position += 1
            if position >= len(text) or text[position] == "]":
                raise ValueError("array has a trailing comma")
            continue
        if position < len(text) and text[position] == "]":
            return values, position + 1
        raise ValueError("array value is not followed by a comma or closing bracket")


def _read_filtered_object(
    text: str,
    position: int,
    decoder: json.JSONDecoder,
    selected_names: set[str],
) -> tuple[dict[str, object], int]:
    """Decode selected object fields and skip large unneeded child values."""
    while position < len(text) and text[position].isspace():
        position += 1
    if position >= len(text) or text[position] != "{":
        raise ValueError("array item must be an object")
    position += 1
    fields: dict[str, object] = {}
    while True:
        while position < len(text) and text[position].isspace():
            position += 1
        if position < len(text) and text[position] == "}":
            return fields, position + 1
        if position >= len(text) or text[position] != '"':
            raise ValueError("object key is not a string")
        key_value, position = decoder.raw_decode(text, position)
        if not isinstance(key_value, str):
            raise ValueError("object key is not a string")
        key = key_value
        if key in fields:
            raise ValueError(f"object has duplicate field: {key}")
        while position < len(text) and text[position].isspace():
            position += 1
        if position >= len(text) or text[position] != ":":
            raise ValueError("object key is missing a colon")
        position += 1
        if key in selected_names:
            while position < len(text) and text[position].isspace():
                position += 1
            value, position = decoder.raw_decode(text, position)
            fields[key] = value
        else:
            position = _skip_json_value(text, position, decoder)
        while position < len(text) and text[position].isspace():
            position += 1
        if position < len(text) and text[position] == ",":
            position += 1
            while position < len(text) and text[position].isspace():
                position += 1
            if position >= len(text) or text[position] == "}":
                raise ValueError("object has a trailing comma")
            continue
        if position < len(text) and text[position] == "}":
            return fields, position + 1
        raise ValueError("object value is not followed by a comma or closing brace")


def read_manifest_fields(path: Path) -> dict[str, object]:
    """Read and validate a manifest while skipping large unneeded JSON payloads."""
    selected_names = {
        "manifest_version",
        "operation",
        "task_id",
        "db_path",
        "db_sha256",
        "store_commit",
        "created_at",
        "run_ids",
        "runs",
        "strategies",
    }
    try:
        if path.is_symlink() or not path.is_file():
            raise ValueError("不是一般檔案或是符號連結")
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeError, ValueError) as exc:
        raise ValueError(f"無法安全讀取：{exc}") from exc
    decoder = json.JSONDecoder()
    position = 0
    while position < len(text) and text[position].isspace():
        position += 1
    if position >= len(text) or text[position] != "{":
        raise ValueError("MERGE_PENDING 根節點必須是 JSON 物件")
    position += 1
    fields: dict[str, object] = {}
    while True:
        while position < len(text) and text[position].isspace():
            position += 1
        if position < len(text) and text[position] == "}":
            position += 1
            break
        if position >= len(text) or text[position] != '"':
            raise ValueError("MERGE_PENDING 欄位名稱格式錯誤")
        key_value, position = decoder.raw_decode(text, position)
        if not isinstance(key_value, str):
            raise ValueError("MERGE_PENDING 欄位名稱必須是字串")
        key = key_value
        if key in fields:
            raise ValueError(f"MERGE_PENDING 有重複欄位：{key}")
        while position < len(text) and text[position].isspace():
            position += 1
        if position >= len(text) or text[position] != ":":
            raise ValueError(f"MERGE_PENDING 欄位 {key} 缺少冒號")
        position += 1
        while position < len(text) and text[position].isspace():
            position += 1
        if key == "runs":
            value, position = _read_filtered_object_array(
                text,
                position,
                decoder,
                {"run_id", "lottery_type", "expected_counts", "observed_counts", "status_counts"},
            )
            fields[key] = value
        elif key == "strategies":
            value, position = _read_filtered_object_array(
                text,
                position,
                decoder,
                {"run_id", "strategy_id", "strategy_version"},
            )
            fields[key] = value
        elif key in selected_names:
            value, position = decoder.raw_decode(text, position)
            fields[key] = value
        else:
            position = _skip_json_value(text, position, decoder)
        while position < len(text) and text[position].isspace():
            position += 1
        if position < len(text) and text[position] == ",":
            position += 1
            while position < len(text) and text[position].isspace():
                position += 1
            if position >= len(text) or text[position] == "}":
                raise ValueError("MERGE_PENDING 有結尾逗號")
            continue
        if position < len(text) and text[position] == "}":
            position += 1
            break
        raise ValueError("MERGE_PENDING 欄位後缺少逗號或右大括號")
    if text[position:].strip():
        raise ValueError("MERGE_PENDING 物件後有多餘內容")
    return fields


def _peek_manifest_header(path: Path) -> tuple[object | None, object | None]:
    """Read the leading version and optional operation fields only."""
    try:
        with path.open("rb") as stream:
            prefix = stream.read(8192).decode("utf-8")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"無法讀取檔頭：{exc}") from exc
    position = 0
    while position < len(prefix) and prefix[position].isspace():
        position += 1
    if position >= len(prefix) or prefix[position] != "{":
        raise ValueError("MERGE_PENDING 根節點必須是 JSON 物件")
    decoder = json.JSONDecoder()

    def field_value(name: str) -> object | None:
        marker = json.dumps(name).encode("utf-8").decode("utf-8")
        field_start = prefix.find(marker, position)
        if field_start < 0:
            return None
        colon = prefix.find(":", field_start + len(marker))
        if colon < 0:
            raise ValueError(f"MERGE_PENDING 欄位 {name} 缺少冒號")
        value_start = colon + 1
        while value_start < len(prefix) and prefix[value_start].isspace():
            value_start += 1
        value, _end = decoder.raw_decode(prefix, value_start)
        return value

    return field_value("manifest_version"), field_value("operation")


def _peek_manifest_run_ids(path: Path) -> tuple[str, ...]:
    """Find the compact top-level run_ids array without decoding large arrays."""
    if path.is_symlink() or not path.is_file():
        raise ValueError("不是一般檔案或是符號連結")
    try:
        with path.open("rb") as stream:
            if os.fstat(stream.fileno()).st_size == 0:
                raise ValueError("MERGE_PENDING 是空檔")
            with mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_READ) as mapped:
                token_start = mapped.find(b'"run_ids"')
                if token_start < 0:
                    raise ValueError("缺少 run_ids")
                position = token_start + len(b'"run_ids"')
                while position < len(mapped) and mapped[position] in b" \t\r\n":
                    position += 1
                if position >= len(mapped) or mapped[position] != ord(":"):
                    raise ValueError("run_ids 欄位缺少冒號")
                position += 1
                while position < len(mapped) and mapped[position] in b" \t\r\n":
                    position += 1
                if position >= len(mapped) or mapped[position] != ord("["):
                    raise ValueError("run_ids 必須是陣列")
                array_start = position
                depth = 0
                in_string = False
                escaped = False
                while position < len(mapped):
                    byte = mapped[position]
                    if in_string:
                        if escaped:
                            escaped = False
                        elif byte == ord("\\"):
                            escaped = True
                        elif byte == ord('"'):
                            in_string = False
                    elif byte == ord('"'):
                        in_string = True
                    elif byte == ord("["):
                        depth += 1
                    elif byte == ord("]"):
                        depth -= 1
                        if depth == 0:
                            decoded_ids: object = json.loads(mapped[array_start : position + 1])
                            if not isinstance(decoded_ids, list):
                                raise ValueError("run_ids 必須是陣列")
                            raw_ids = cast(list[object], decoded_ids)
                            if any(
                                not isinstance(run_id, str) or not run_id for run_id in raw_ids
                            ):
                                raise ValueError("run_ids 有無效值")
                            return tuple(cast(str, run_id) for run_id in raw_ids)
                    position += 1
                raise ValueError("run_ids 陣列未關閉")
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"無法讀取 run_ids：{exc}") from exc


def inspect_stage_manifest(
    path: Path,
    *,
    imported_run_ids: set[str] | None = None,
) -> StageSummary:
    """Validate a versioned stage manifest and return its complete identities."""
    try:
        version, operation = _peek_manifest_header(path)
        if operation is not None:
            return StageSummary(path, "不屬於回放匯入", frozenset(), frozenset(), {})
        if version != 2:
            return StageSummary(
                path,
                "格式錯誤",
                frozenset(),
                frozenset(),
                {},
                ("需要 manifest_version=2",),
            )
        run_ids = _peek_manifest_run_ids(path)
        if imported_run_ids is not None and run_ids and set(run_ids) <= imported_run_ids:
            return StageSummary(path, "已匯入", frozenset(run_ids), frozenset(), {})
    except ValueError as exc:
        return StageSummary(path, "格式錯誤", frozenset(), frozenset(), {}, (str(exc),))
    try:
        manifest = read_manifest_fields(path)
    except ValueError as exc:
        return StageSummary(path, "格式錯誤", frozenset(), frozenset(), {}, (str(exc),))
    if manifest.get("operation") is not None:
        return StageSummary(
            path,
            "不屬於回放匯入",
            frozenset(),
            frozenset(),
            {},
        )
    if manifest.get("manifest_version") != 2:
        return StageSummary(
            path,
            "格式錯誤",
            frozenset(),
            frozenset(),
            {},
            ("需要 manifest_version=2",),
        )
    task_id = manifest.get("task_id")
    if not isinstance(task_id, str) or not task_id.strip():
        return StageSummary(path, "格式錯誤", frozenset(), frozenset(), {}, ("缺少 task_id",))
    raw_run_ids = manifest.get("run_ids")
    raw_runs = manifest.get("runs")
    raw_strategies = manifest.get("strategies")
    if not isinstance(raw_run_ids, list) or not raw_run_ids:
        return StageSummary(
            path, "格式錯誤", frozenset(), frozenset(), {}, ("run_ids 必須是非空陣列",)
        )
    if not isinstance(raw_runs, list) or not isinstance(raw_strategies, list):
        return StageSummary(
            path,
            "格式錯誤",
            frozenset(),
            frozenset(),
            {},
            ("runs 與 strategies 必須是陣列",),
        )
    run_ids_raw = cast(list[object], raw_run_ids)
    if any(not isinstance(item, str) or not item for item in run_ids_raw):
        return StageSummary(
            path, "格式錯誤", frozenset(), frozenset(), {}, ("run_ids 有無效值",)
        )
    run_ids = tuple(cast(str, item) for item in run_ids_raw)
    if len(set(run_ids)) != len(run_ids):
        return StageSummary(path, "格式錯誤", frozenset(), frozenset(), {}, ("run_ids 重複",))
    runs_by_id: dict[str, dict[str, object]] = {}
    run_order: list[str] = []
    issues: list[str] = []
    incomplete_runs: list[str] = []
    for index, raw_run in enumerate(cast(list[object], raw_runs)):
        if not isinstance(raw_run, dict):
            issues.append(f"runs[{index}] 不是物件")
            continue
        run = cast(dict[str, object], raw_run)
        run_id = run.get("run_id")
        lottery = run.get("lottery_type")
        if not isinstance(run_id, str) or not run_id or lottery not in LOTTERY_ORDER:
            issues.append(f"runs[{index}] 缺少 run_id 或彩種不支援")
            continue
        if run_id in runs_by_id:
            issues.append(f"run_id 重複：{run_id}")
            continue
        runs_by_id[run_id] = run
        run_order.append(run_id)
        expected = run.get("expected_counts")
        observed = run.get("observed_counts")
        status_counts = run.get("status_counts")
        complete = isinstance(expected, dict) and isinstance(observed, dict)
        if complete:
            expected_map = cast(dict[str, object], expected)
            observed_map = cast(dict[str, object], observed)
            for field in ("cells", "targets", "strategies"):
                if (
                    type(expected_map.get(field)) is not int
                    or type(observed_map.get(field)) is not int
                ):
                    complete = False
                    break
                if expected_map[field] != observed_map[field]:
                    complete = False
            if isinstance(status_counts, dict):
                statuses = cast(dict[str, object], status_counts)
                if any(type(value) is not int or value < 0 for value in statuses.values()):
                    complete = False
                if any(
                    cast(int, statuses.get(status, 0)) > 0
                    for status in INCOMPLETE_CELL_STATUSES
                ):
                    complete = False
            else:
                complete = False
        else:
            complete = False
        if not complete:
            incomplete_runs.append(run_id)
    if tuple(run_order) != run_ids:
        issues.append("run_ids 與 runs 的順序或內容不一致")
    if issues:
        return StageSummary(
            path,
            "格式錯誤",
            frozenset(run_ids),
            frozenset(),
            {},
            tuple(issues),
            str(manifest.get("created_at", "")),
        )
    identities: set[Identity] = set()
    identities_by_run: dict[str, set[Identity]] = {run_id: set() for run_id in run_ids}
    seen_pairs: set[tuple[str, str, str]] = set()
    for index, raw_strategy in enumerate(cast(list[object], raw_strategies)):
        if not isinstance(raw_strategy, dict):
            issues.append(f"strategies[{index}] 不是物件")
            continue
        strategy = cast(dict[str, object], raw_strategy)
        run_id = strategy.get("run_id")
        strategy_id = strategy.get("strategy_id")
        version = strategy.get("strategy_version")
        if (
            not isinstance(run_id, str)
            or run_id not in runs_by_id
            or not isinstance(strategy_id, str)
            or not strategy_id.strip()
            or not isinstance(version, str)
            or not version.strip()
        ):
            issues.append(f"strategies[{index}] 缺少有效策略身分或 run_id")
            continue
        lottery = cast(str, runs_by_id[run_id]["lottery_type"])
        identity = (lottery, strategy_id, version)
        pair = (run_id, strategy_id, version)
        if pair in seen_pairs:
            issues.append(f"run {run_id} 的策略身分重複：{strategy_id}")
            continue
        seen_pairs.add(pair)
        identities.add(identity)
        identities_by_run[run_id].add(identity)
    if issues:
        return StageSummary(
            path,
            "格式錯誤",
            frozenset(run_ids),
            frozenset(),
            {},
            tuple(issues),
            str(manifest.get("created_at", "")),
        )
    if incomplete_runs:
        return StageSummary(
            path,
            "回放未完成",
            frozenset(run_ids),
            frozenset(identities),
            {run_id: frozenset(values) for run_id, values in identities_by_run.items()},
            (f"未完成 run：{', '.join(incomplete_runs)}",),
            str(manifest.get("created_at", "")),
        )
    if imported_run_ids is not None and set(run_ids) <= imported_run_ids:
        return StageSummary(
            path,
            "已匯入",
            frozenset(run_ids),
            frozenset(identities),
            {run_id: frozenset(values) for run_id, values in identities_by_run.items()},
            (),
            str(manifest.get("created_at", "")),
        )
    source_field = manifest.get("db_path")
    return StageSummary(
        path,
        "待匯入",
        frozenset(run_ids),
        frozenset(identities),
        {run_id: frozenset(values) for run_id, values in identities_by_run.items()},
        (),
        str(manifest.get("created_at", "")),
        Path(source_field) if isinstance(source_field, str) else None,
    )


def _scan_one_directory(directory: Path) -> tuple[list[Path], list[Path], str | None]:
    """Return direct manifest paths, child directories, and a scan error."""
    manifests: list[Path] = []
    child_directories: list[Path] = []
    try:
        with os.scandir(directory) as entries:
            for entry in entries:
                if entry.name == "MERGE_PENDING.json":
                    manifests.append(Path(entry.path))
                try:
                    if entry.is_dir(follow_symlinks=False):
                        child_directories.append(Path(entry.path))
                except OSError as exc:
                    return [], [], f"{entry.path}: {exc}"
    except OSError as exc:
        return [], [], f"{directory}: {exc}"
    return manifests, child_directories, None


def discover_manifests(scratch_root: Path, *, max_directory_depth: int = 5) -> list[Path]:
    """Find manifests without opening them, using concurrent bounded directory scans."""
    found: list[Path] = []
    pending: list[Path] = [scratch_root]
    errors: list[str] = []
    with ThreadPoolExecutor(max_workers=16) as executor:
        for depth in range(max_directory_depth + 1):
            if not pending:
                break
            results: list[tuple[list[Path], list[Path], str | None]] = list(
                executor.map(_scan_one_directory, pending)
            )
            next_pending: list[Path] = []
            for manifests, child_directories, error in results:
                found.extend(manifests)
                if error is not None:
                    errors.append(error)
                if depth < max_directory_depth:
                    next_pending.extend(child_directories)
            pending = next_pending
    if errors:
        shown = "; ".join(errors[:5])
        extra = len(errors) - 5
        if extra > 0:
            shown += f"；另有 {extra} 個目錄無法讀取"
        raise ProgressError(f"暫存區掃描不完整：{shown}")
    return sorted(set(found), key=lambda item: item.as_posix())


def method_count(
    identities: Iterable[Identity],
    *,
    paired_replacements: set[tuple[Identity, Identity]] | None = None,
) -> int:
    """Count one current method per source replacement pair in the denominator."""
    values = set(identities)
    pairs = replacement_pairs(values) if paired_replacements is None else paired_replacements
    replaced_ids = {old_identity for old_identity, _new_identity in pairs}
    return len(values - replaced_ids)


def replacement_pairs(identities: Iterable[Identity]) -> set[tuple[Identity, Identity]]:
    """Return old/new identity pairs implied by the documented source suffixes."""
    values = set(identities)
    identity_by_id: dict[tuple[str, str], Identity] = {}
    for identity in sorted(values):
        identity_by_id.setdefault((identity[0], identity[1]), identity)
    pairs: set[tuple[Identity, Identity]] = set()
    for revised_identity in values:
        lottery, strategy_id, _version = revised_identity
        base_id = strategy_id
        for suffix in _SOURCE_SUFFIXES:
            if suffix in strategy_id:
                base_id = strategy_id.replace(suffix, "")
                break
        if base_id == strategy_id:
            continue
        old_identity = identity_by_id.get((lottery, base_id))
        if old_identity is not None:
            pairs.add((old_identity, revised_identity))
    return pairs


def _pct(numerator: int, denominator: int) -> float | None:
    return round(100 * numerator / denominator, 1) if denominator else None


def allocate_rank_credit(
    stages: Sequence[StageSummary],
    eligible: set[Identity],
    enabled: set[Identity],
    imported_runs: set[str],
    unknown_runs: set[str],
    inspect: Callable[[StageSummary], tuple[StageRank, ...]],
) -> tuple[dict[Identity, Path], dict[Path, tuple[StageRank, ...]], dict[Path, str]]:
    """Give overlapping pending identities to a ranked or more complete source."""
    candidates: dict[Identity, list[StageSummary]] = {}
    for stage in sorted(stages, key=lambda row: (row.created_at, row.path.as_posix())):
        if stage.status != "待匯入":
            continue
        available: set[Identity] = set()
        for run_id in stage.run_ids - imported_runs - unknown_runs:
            available.update(stage.identities_by_run.get(run_id, frozenset()))
        for identity in available & eligible - enabled:
            candidates.setdefault(identity, []).append(stage)
    assessed: dict[Path, tuple[StageRank, ...]] = {}
    errors: dict[Path, str] = {}
    indexed: dict[Path, dict[Identity, StageRank]] = {}
    owners: dict[Identity, Path] = {}
    for identity, choices in sorted(candidates.items()):
        best_path = choices[0].path
        best_score = (-1, -10**9, 0)
        for stage in choices:
            if stage.path not in indexed and stage.path not in errors:
                try:
                    result = inspect(stage)
                    assessed[stage.path] = result
                    indexed[stage.path] = {item.key: item for item in result}
                except Exception as exc:
                    errors[stage.path] = f"{type(exc).__name__}: {exc}"
            item = indexed.get(stage.path, {}).get(identity)
            if item is None or item.ranked is None:
                score = (0, -10**9, 0)
            elif item.ranked:
                score = (2, 0, item.total_periods)
            else:
                score = (1, -len(item.draw_ids) if item.draw_ids else -10**9, item.total_periods)
            if score > best_score:
                best_path, best_score = stage.path, score
            if item is not None and item.ranked is True:
                break
        owners[identity] = best_path
    return owners, assessed, errors


def build_report(
    *,
    main_commit: str,
    executable: set[Identity],
    exclusions: set[Identity],
    exclusion_entry_count: int,
    enabled_from_database: set[Identity],
    imported_run_ids: set[str],
    stage_summaries: Sequence[StageSummary],
    ranking_snapshot: Mapping[str, object] | None = None,
    imported_identities_by_run: Mapping[str, frozenset[Identity]] | None = None,
    partial_run_ids: set[str] | None = None,
    unknown_run_ids: set[str] | None = None,
    source_statuses: Mapping[Identity, str] | None = None,
    rank_owners: Mapping[Identity, Path] | None = None,
    rank_assessments: Mapping[Path, tuple[StageRank, ...]] | None = None,
    rank_errors: Mapping[Path, str] | None = None,
) -> dict[str, object]:
    """Build the same normalized report used by text and JSON output."""
    matched_exclusions = executable & exclusions
    denominator_identities = executable - exclusions
    enabled = (enabled_from_database & executable) - exclusions
    denominator_replacements = replacement_pairs(denominator_identities)
    known_pending: set[Identity] = set()
    registered_nonblocking_pending: set[Identity] = set()
    blocked_pending: set[Identity] = set()
    unregistered_pending: set[Identity] = set()
    unknown_pending: set[Identity] = set()
    imported_not_enabled_total: set[Identity] = set()
    files: list[dict[str, object]] = []
    issues: list[dict[str, object]] = []
    unknown_import_runs = unknown_run_ids or set()
    known_imported_runs = imported_run_ids - unknown_import_runs
    ordered = sorted(stage_summaries, key=lambda row: (row.created_at, row.path.as_posix()))
    stage_order = {stage.path: index for index, stage in enumerate(ordered)}
    for stage in ordered:
        if stage.status in {"不屬於回放匯入", "已匯入"}:
            if stage.status == "不屬於回放匯入":
                continue
        elif stage.status not in {"待匯入", "回放未完成"}:
            issues.append(
                {
                    "file": stage.path.name,
                    "path": str(stage.path),
                    "status": stage.status,
                    "issues": list(stage.issues),
                }
            )
            continue
        all_stage_identities = set(stage.identities)
        if not all_stage_identities:
            for identities in stage.identities_by_run.values():
                all_stage_identities.update(identities)
        unknown_runs_for_stage = stage.run_ids & unknown_import_runs
        not_imported = stage.run_ids - known_imported_runs - unknown_runs_for_stage
        imported_runs_for_stage = stage.run_ids & known_imported_runs
        pending_identities: set[Identity] = set()
        if stage.status == "待匯入":
            for run_id in sorted(not_imported):
                pending_identities.update(stage.identities_by_run.get(run_id, frozenset()))
        formal_for_stage: set[Identity] = set()
        if imported_identities_by_run is not None:
            for run_id in stage.run_ids & known_imported_runs:
                formal_for_stage.update(imported_identities_by_run.get(run_id, frozenset()))
        all_stage_identities.update(formal_for_stage)
        unknown: set[Identity] = all_stage_identities - executable
        excluded: set[Identity] = all_stage_identities & exclusions & executable
        known_pending_for_file = pending_identities & denominator_identities
        registered_nonblocking_for_file = {
            identity
            for identity in known_pending_for_file
            if source_statuses is not None
            and (status := source_statuses.get(identity)) in CONCLUSIONS
            and status not in BLOCKING_CONCLUSIONS
        }
        blocked_for_file = {
            identity
            for identity in known_pending_for_file
            if source_statuses is not None
            and source_statuses.get(identity) in BLOCKING_CONCLUSIONS
        }
        unregistered_for_file = {
            identity
            for identity in known_pending_for_file
            if source_statuses is not None and identity not in source_statuses
        }
        unknown_for_file = {
            identity
            for identity in known_pending_for_file
            if source_statuses is not None
            and identity in source_statuses
            and source_statuses[identity] not in CONCLUSIONS
        }
        already_enabled: set[Identity] = known_pending_for_file & enabled
        if rank_owners is None:
            already_pending = known_pending_for_file & known_pending
            additions = known_pending_for_file - enabled - known_pending
            known_pending.update(known_pending_for_file)
        else:
            potential = known_pending_for_file - enabled
            additions = {
                identity for identity in potential if rank_owners.get(identity) == stage.path
            }
            already_pending = potential - additions
            known_pending.update(additions)
        source_counts = {status: 0 for status in sorted(CONCLUSIONS)}
        source_counts.update({"UNREGISTERED": 0, "UNKNOWN": 0})
        if source_statuses is not None:
            for identity in all_stage_identities:
                status = source_statuses.get(identity)
                if status is None:
                    source_counts["UNREGISTERED"] += 1
                elif status in CONCLUSIONS:
                    source_counts[status] += 1
                else:
                    source_counts["UNKNOWN"] += 1
        imported_not_enabled = formal_for_stage - enabled
        partially_imported_runs: set[str] = set()
        if partial_run_ids is not None:
            partially_imported_runs = partially_imported_runs | (
                stage.run_ids & partial_run_ids & known_imported_runs
            )
        partial_imported: set[Identity] = set()
        if imported_identities_by_run is not None:
            for run_id in partially_imported_runs:
                partial_imported.update(imported_identities_by_run.get(run_id, frozenset()))
        imported_not_enabled_total.update(formal_for_stage - enabled)
        registered_nonblocking_pending.update(registered_nonblocking_for_file)
        blocked_pending.update(blocked_for_file)
        unregistered_pending.update(unregistered_for_file)
        unknown_pending.update(unknown_for_file)
        files.append(
            {
                "file": stage.path.name,
                "path": str(stage.path),
                "source_database": (
                    str(stage.source_path) if stage.source_path is not None else None
                ),
                "status": stage.status,
                "run_count_pending": len(not_imported),
                "strategy_count_in_file": len(all_stage_identities),
                "new_strategy_count": len(additions),
                "already_enabled_count": len(already_enabled),
                "already_pending_count": len(already_pending),
                "excluded_count": len(excluded),
                "imported_strategy_count": len(formal_for_stage),
                "imported_enabled_count": len(formal_for_stage & enabled),
                "imported_not_enabled_count": len(imported_not_enabled),
                "file_mixed_import_state": bool(imported_runs_for_stage and not_imported),
                "import_state_unknown_run_count": len(unknown_runs_for_stage),
                "partial_import_run_count": len(partially_imported_runs),
                "partial_import_count": len(partial_imported),
                "partial_import_not_enabled_count": len(partial_imported - enabled),
                "source_status_counts": source_counts,
                "source_registered_nonblocking_count": len(registered_nonblocking_for_file),
                "source_blocked_count": len(blocked_for_file),
                "source_unregistered_count": len(unregistered_for_file),
                "source_unknown_count": len(unknown_for_file),
                "outside_current_list": sorted(
                    {identity[1] for identity in unknown}
                ),
                "cumulative_enabled": len(enabled | known_pending),
                "cumulative_percent": _pct(
                    len(enabled | known_pending), len(denominator_identities)
                ),
                "cumulative_registered_nonblocking": len(
                    enabled | registered_nonblocking_pending | registered_nonblocking_for_file
                ),
                "cumulative_registered_nonblocking_percent": _pct(
                    len(enabled | registered_nonblocking_pending | registered_nonblocking_for_file),
                    len(denominator_identities),
                ),
            }
        )
        if rank_assessments is not None and stage.path in rank_assessments:
            inspected = rank_assessments[stage.path]
            files[-1]["full_ranked_count"] = sum(item.ranked is True for item in inspected)
            files[-1]["full_rank_total"] = len(inspected)
            files[-1]["full_rank_unknown_count"] = sum(item.ranked is None for item in inspected)
            files[-1]["full_rank_exceptions"] = [
                {"identity": list(item.key), "reasons": list(item.reasons),
                 "draw_ids": list(item.draw_ids), "total_periods": item.total_periods}
                for item in inspected if item.ranked is not True
            ]
        if rank_errors is not None and stage.path in rank_errors:
            files[-1]["full_rank_error"] = rank_errors[stage.path]
        if rank_owners is not None:
            files[-1]["rank_credit_reassigned_count"] = sum(
                1 for identity in known_pending_for_file - enabled
                if (owner := rank_owners.get(identity)) is not None
                and stage_order.get(owner, -1) > stage_order[stage.path]
            )
        if unknown:
            issues.append(
                {
                    "file": stage.path.name,
                    "path": str(stage.path),
                    "status": "清單外策略",
                    "issues": sorted({identity[1] for identity in unknown}),
                }
            )
        if stage.status == "回放未完成":
            issues.append(
                {
                    "file": stage.path.name,
                    "path": str(stage.path),
                    "status": stage.status,
                    "issues": list(stage.issues),
                }
            )
        if unknown_runs_for_stage:
            issues.append(
                {
                    "file": stage.path.name,
                    "path": str(stage.path),
                    "status": "UNKNOWN：正式庫缺少可比較的挑選期分母",
                    "issues": sorted(unknown_runs_for_stage),
                }
            )
    uncovered = denominator_identities - enabled - known_pending
    ranked: dict[str, object] | None = None
    formal_ranked_ids: set[Identity] | None = None
    selection_ranked_ids: set[Identity] | None = None
    selection_bounded_preview: dict[str, object] | None = None
    snapshot_status = "沒有目前有效的排行快照；只顯示已啟用進度。"
    snapshot_source: dict[str, object] | None = None
    if ranking_snapshot is not None:
        snapshot_source = {
            key: ranking_snapshot[key]
            for key in (
                "database",
                "database_file_stat",
                "window",
                "main_commit",
                "read_mode",
                "selection_end_by_lottery",
                "last_target_by_lottery",
                "lineage_verified",
                "ui_comparable",
                "ui_comparability_reason",
                "identity_sha256",
                "ranking_seconds_by_lottery",
                "ranking_elapsed_seconds",
                "peak_rss_before_mib",
                "peak_rss_after_mib",
                "peak_rss_delta_mib",
            )
            if key in ranking_snapshot
        }
        snapshot_source["exclusion_entry_count"] = exclusion_entry_count
        ranking_is_current = (
            ranking_snapshot.get("window") == "FULL"
            and ranking_snapshot.get("main_commit") == main_commit
            and ranking_snapshot.get("lineage_verified") is True
            and ranking_snapshot.get("ui_comparable") is True
        )
        raw_ranked = ranking_snapshot.get("ranked_identities")
        if ranking_is_current and isinstance(raw_ranked, list):
            ranked_ids: set[Identity] = set()
            for value in cast(list[object], raw_ranked):
                if not isinstance(value, list):
                    continue
                parts = cast(list[object], value)
                if len(parts) != 3 or not all(isinstance(part, str) for part in parts):
                    continue
                ranked_ids.add((cast(str, parts[0]), cast(str, parts[1]), cast(str, parts[2])))
            ranked_ids &= denominator_identities
            formal_ranked_ids = ranked_ids
            ranked = {
                "count": len(ranked_ids),
                "by_lottery": {
                    lottery: sum(identity[0] == lottery for identity in ranked_ids)
                    for lottery in LOTTERY_ORDER
                },
            }
            snapshot_status = "已讀取排行快照。"
        else:
            snapshot_status = "UNKNOWN：排行快照缺漏、過期、非 FULL、來源不符或無法對上 UI。"
        preview_is_current = (
            ranking_snapshot.get("window") == "FULL"
            and ranking_snapshot.get("main_commit") == main_commit
            and ranking_snapshot.get("lineage_verified") is True
            and ranking_snapshot.get("read_mode") == "EXPERIMENT_SELECTION_BOUNDED"
        )
        raw_preview = ranking_snapshot.get("selection_bounded_ranked_identities")
        if preview_is_current and isinstance(raw_preview, list):
            preview_ids: set[Identity] = set()
            for value in cast(list[object], raw_preview):
                if not isinstance(value, list):
                    continue
                parts = cast(list[object], value)
                if len(parts) != 3 or not all(isinstance(part, str) for part in parts):
                    continue
                preview_ids.add(
                    (cast(str, parts[0]), cast(str, parts[1]), cast(str, parts[2]))
                )
            preview_ids &= denominator_identities
            selection_ranked_ids = preview_ids
            selection_bounded_preview = {
                "status": "UNKNOWN：安全挑選期預覽尚未證明等同 UI FULL。",
                "count": len(preview_ids),
                "identity_sha256": ranking_snapshot.get("identity_sha256"),
                "by_lottery": {
                    lottery: sum(identity[0] == lottery for identity in preview_ids)
                    for lottery in LOTTERY_ORDER
                },
            }
    enabled_by_lottery = {
        lottery: sum(identity[0] == lottery for identity in enabled)
        for lottery in LOTTERY_ORDER
    }
    denominator_by_lottery = {
        lottery: sum(identity[0] == lottery for identity in denominator_identities)
        for lottery in LOTTERY_ORDER
    }
    summary = {
        "enabled": len(enabled),
        "denominator": len(denominator_identities),
        "percent": _pct(len(enabled), len(denominator_identities)),
        "enabled_methods": method_count(enabled, paired_replacements=denominator_replacements),
        "denominator_methods": method_count(
            denominator_identities, paired_replacements=denominator_replacements
        ),
        "method_percent": _pct(
            method_count(enabled, paired_replacements=denominator_replacements),
            method_count(denominator_identities, paired_replacements=denominator_replacements),
        ),
        "replacement_pairs": len(denominator_replacements),
    }
    pending_source_projection = {
        "status": "UNKNOWN"
        if source_statuses is None
        else "KNOWN_SOURCE_CONCLUSIONS_ONLY",
        "assumed_all_pending": len(known_pending),
        "registered_nonblocking_pending": len(registered_nonblocking_pending),
        "source_blocked_pending": len(blocked_pending),
        "source_unregistered_pending": len(unregistered_pending),
        "source_unknown_pending": len(unknown_pending),
        "imported_not_enabled": len(imported_not_enabled_total),
        "projected_enabled": len(enabled | registered_nonblocking_pending),
        "projected_percent": _pct(
            len(enabled | registered_nonblocking_pending), len(denominator_identities)
        ),
        "projected_by_lottery": {
            lottery: sum(
                identity[0] == lottery
                for identity in enabled | registered_nonblocking_pending
            )
            for lottery in LOTTERY_ORDER
        },
    }
    result: dict[str, object] = {
        "schema": "msa-progress/1",
        "strategy_source": {
            "ref": "origin/main",
            "commit": main_commit,
            "executable_count": len(executable),
        },
        "denominator": {
            "executable_count": len(executable),
            "exclusion_entries": exclusion_entry_count,
            "matched_exclusions": len(matched_exclusions),
            "exclusion_entries_not_in_current_list": sorted(
                identity[1] for identity in exclusions - executable
            ),
            "count": len(denominator_identities),
            "by_lottery": denominator_by_lottery,
        },
        "enabled": {
            "definition": "正式回放庫 replay_backfill_execution_lineage 的 ACTIVATE 決策",
            "count": len(enabled),
            "by_lottery": enabled_by_lottery,
            "method_count": method_count(enabled, paired_replacements=denominator_replacements),
        },
        "methods": {
            "enabled": method_count(enabled, paired_replacements=denominator_replacements),
            "denominator": method_count(
                denominator_identities, paired_replacements=denominator_replacements
            ),
            "percent": _pct(
                method_count(enabled, paired_replacements=denominator_replacements),
                method_count(denominator_identities, paired_replacements=denominator_replacements),
            ),
            "replacement_pairs": len(denominator_replacements),
        },
        "ranking_snapshot": {
            "status": snapshot_status,
            "ranked": ranked,
            "selection_bounded_preview": selection_bounded_preview,
            "source": snapshot_source,
        },
        "pending_files": files,
        "issues": issues,
        "uncovered_count": len(uncovered),
        "uncovered_strategies": [
            {"lottery_type": lottery, "strategy_id": strategy_id, "strategy_version": version}
            for lottery, strategy_id, version in sorted(uncovered)
        ],
        "summary": summary,
        "pending_source_projection": pending_source_projection,
    }
    if rank_owners is not None:
        new_ranked: set[Identity] = set()
        unknown_ranks: set[Identity] = set()
        for identity, owner in rank_owners.items():
            match = next(
                (item for item in (rank_assessments or {}).get(owner, ()) if item.key == identity),
                None,
            )
            if match is None or match.ranked is None:
                unknown_ranks.add(identity)
            elif match.ranked:
                new_ranked.add(identity)
        forecast_count = (
            len((formal_ranked_ids | new_ranked) & denominator_identities)
            if formal_ranked_ids is not None and not unknown_ranks and not rank_errors else None
        )
        result["full_rank_forecast"] = {
            "count": forecast_count,
            "selection_bounded_count": (
                len((selection_ranked_ids | new_ranked) & denominator_identities)
                if selection_ranked_ids is not None and not unknown_ranks and not rank_errors
                else None
            ),
            "denominator": len(denominator_identities),
            "pending_ranked_count": len(new_ranked),
            "pending_unknown_count": len(unknown_ranks),
            "status": "UNKNOWN" if forecast_count is None else "ESTIMATE",
        }
    return result


def render_text(report: Mapping[str, object]) -> str:
    """Render the normalized progress report in the required order."""
    denominator = cast(dict[str, object], report["denominator"])
    enabled = cast(dict[str, object], report["enabled"])
    methods = cast(dict[str, object], report["methods"])
    snapshot = cast(dict[str, object], report["ranking_snapshot"])
    summary = cast(dict[str, object], report["summary"])
    by_lottery = cast(dict[str, int], denominator["by_lottery"])
    enabled_by_lottery = cast(dict[str, int], enabled["by_lottery"])
    exclusion_misses = len(
        cast(list[object], denominator["exclusion_entries_not_in_current_list"])
    )
    lines = [
        (
            f"分母：可執行 {denominator['executable_count']} 組，排除清單 "
            f"{denominator['exclusion_entries']} 筆；"
            f"其中命中 {denominator['matched_exclusions']} 筆，"
            f"清單外 {exclusion_misses} 筆；"
            f"有效分母 {denominator['count']} 組 "
            f"（大樂透 {by_lottery['BIG_LOTTO']}、今彩539 {by_lottery['DAILY_539']}、"
            f"威力彩 {by_lottery['POWER_LOTTO']}）。"
        ),
        (
            f"已啟用：{enabled['count']} 組 "
            f"（大樂透 {enabled_by_lottery['BIG_LOTTO']}、"
            f"今彩539 {enabled_by_lottery['DAILY_539']}、"
            f"威力彩 {enabled_by_lottery['POWER_LOTTO']}），"
            f"占分母 {_pct_text(summary['percent'])}。"
        ),
        (
            f"每個方法只算一次：{methods['enabled']}／{methods['denominator']}＝"
            f"{_pct_text(methods['percent'])}；修正版配對 {methods['replacement_pairs']} 組。"
        ),
        f"名次：{snapshot['status']}",
    ]
    preview = snapshot.get("selection_bounded_preview")
    if isinstance(preview, dict):
        by_lottery = cast(dict[str, int], preview["by_lottery"])
        raw_timing = snapshot.get("source")
        timing_line = ""
        if isinstance(raw_timing, dict):
            timing = cast(dict[str, object], raw_timing)
            raw_seconds = timing.get("ranking_seconds_by_lottery")
            if not isinstance(raw_seconds, dict):
                raw_seconds = {}
            seconds = cast(dict[str, float], raw_seconds)
            timing_line = (
                f"計時秒數大樂透 {seconds.get('BIG_LOTTO', 0):.3f}、"
                f"今彩539 {seconds.get('DAILY_539', 0):.3f}、"
                f"威力彩 {seconds.get('POWER_LOTTO', 0):.3f}；"
                f"整體 {cast(float, timing.get('ranking_elapsed_seconds', 0.0)):.3f} 秒，"
                f"RSS 峰值差 {cast(float, timing.get('peak_rss_delta_mib', 0.0)):.1f} MiB。"
            )
        lines.append(
            f"  挑選期界線內 FULL 預覽 {preview['count']} 組，"
            f"大樂透 {by_lottery['BIG_LOTTO']}、今彩539 {by_lottery['DAILY_539']}、"
            f"威力彩 {by_lottery['POWER_LOTTO']}；UI FULL 對照仍為 UNKNOWN。 {timing_line}"
        )
    for item in cast(list[dict[str, object]], report["pending_files"]):
        if item["status"] == "待匯入":
            overlap_label = "其他檔案" if "rank_credit_reassigned_count" in item else "前面檔案"
            lines.append(
                f"待匯入 {item['file']}：單檔淨新增 {item['new_strategy_count']} 組；"
                f"已啟用重疊 {item['already_enabled_count']} 組、排除 {item['excluded_count']} 組；"
                f"和{overlap_label}重疊 {item['already_pending_count']} 組；"
                f"匯入後 {item['cumulative_enabled']}／{denominator['count']}＝"
                f"{_pct_text(item['cumulative_percent'])}。"
            )
            if item["file_mixed_import_state"]:
                lines.append(
                    f"  同檔匯入狀態混合：已有 {item['imported_strategy_count']} 組入庫，"
                    f"仍有 {item['run_count_pending']} 個 run 待匯入。"
                )
            reassigned = item.get("rank_credit_reassigned_count")
            if isinstance(reassigned, int) and reassigned:
                lines.append(f"  {reassigned} 組由後續有名次或缺漏較少的檔案承接。")
            if "full_ranked_count" in item:
                lines.append(
                    f"  會有全期名次 {item['full_ranked_count']}/{item['full_rank_total']}；"
                    f"無法判定 {item['full_rank_unknown_count']}。"
                )
                exceptions = cast(list[dict[str, object]], item["full_rank_exceptions"])
                for exception in exceptions:
                    identity = cast(list[str], exception["identity"])
                    reasons = cast(list[str], exception["reasons"])
                    lines.append(f"    {'|'.join(identity)}：{', '.join(reasons) or '原因不明'}")
            if isinstance(rank_error := item.get("full_rank_error"), str):
                lines.append(f"  全期名次 UNKNOWN：{rank_error}")
        else:
            lines.append(
                f"{item['status']} {item['file']}：正式庫匯入 "
                f"{item['imported_strategy_count']} 組，"
                f"已啟用 {item['imported_enabled_count']} 組、已匯入未啟用 "
                f"{item['imported_not_enabled_count']} 組；部分匯入 "
                f"{item['partial_import_run_count']} 個 run、"
                f"{item['partial_import_count']} 組，其中未啟用 "
                f"{item['partial_import_not_enabled_count']} 組。"
            )
        unknown_run_count = item.get("import_state_unknown_run_count", 0)
        if isinstance(unknown_run_count, int) and unknown_run_count > 0:
            lines.append(
                f"  匯入狀態 UNKNOWN：{unknown_run_count} 個 run 的挑選期分母無法可靠判定；"
                "未計入已匯入或待匯入。"
            )
        source_counts = cast(dict[str, int], item["source_status_counts"])
        lines.append(
            "  原始來源對票："
            + "、".join(
                f"{status} {source_counts[status]}"
                for status in (
                    "SAME",
                    "TIE_ONLY",
                    "DIFFERENT",
                    "UNSEEDED",
                    "UNRESOLVED",
                    "NO_ORIGINAL",
                    "UNREGISTERED",
                    "UNKNOWN",
                )
            )
            + "."
        )
        if item["status"] == "待匯入":
            lines.append(
                f"  來源已登記且不阻擋的待匯入 {item['source_registered_nonblocking_count']} 組；"
                f"來源阻擋 {item['source_blocked_count']} 組、未登記 "
                f"{item['source_unregistered_count']} 組、狀態未知 "
                f"{item['source_unknown_count']} 組。"
            )
        outside = cast(list[str], item["outside_current_list"])
        if outside:
            lines.append(f"  清單外策略：{', '.join(outside)}")
    projection = cast(dict[str, object], report["pending_source_projection"])
    if projection["status"] == "UNKNOWN":
        lines.append("待匯入來源投影：UNKNOWN，來源登記尚未載入。")
    else:
        lines.append(
            "待匯入來源投影："
            f"全部假設 {projection['assumed_all_pending']} 組；"
            f"有明確登記且不阻擋 {projection['registered_nonblocking_pending']} 組；"
            f"來源阻擋 {projection['source_blocked_pending']} 組；"
            f"未登記 {projection['source_unregistered_pending']} 組；"
            f"正式已匯入未啟用 {projection['imported_not_enabled']} 組。"
        )
        lines.append(
            "  只把明確登記且不阻擋的待匯入策略加入投影："
            f"{projection['projected_enabled']}／{denominator['count']}＝"
            f"{_pct_text(projection['projected_percent'])}；此為來源狀態情境，"
            "不代表已啟用或可正式匯入。"
        )
    for item in cast(list[dict[str, object]], report["issues"]):
        details = cast(list[object], item["issues"])
        lines.append(
            f"待確認 {item['file']}：{item['status']}；"
            f"{'；'.join(str(value) for value in details) or '未提供原因'}。"
        )
    uncovered = cast(list[dict[str, object]], report["uncovered_strategies"])
    lines.append(f"沒有任何完整待匯入檔涵蓋：{len(uncovered)} 組策略。")
    if uncovered:
        lines.append(
            "  "
            + ", ".join(
                f"{row['lottery_type']}:{row['strategy_id']}@{row['strategy_version']}"
                for row in uncovered
            )
        )
    if isinstance(forecast := report.get("full_rank_forecast"), dict):
        value = cast(dict[str, object], forecast)
        count = value.get("count")
        rendered_count = str(count) if type(count) is int else "UNKNOWN"
        lines.append(
            f"全部匯入後，預計有全期名次 {rendered_count}/{value['denominator']}；"
            f"待匯入已確認 {value['pending_ranked_count']}、"
            f"無法判定 {value['pending_unknown_count']}。"
        )
        selection_count = value.get("selection_bounded_count")
        if type(selection_count) is int:
            lines.append(
                f"挑選期內參考估計 {selection_count}/{value['denominator']}；"
                "與 UI 全期排行可能不同。"
            )
    lines.append(
        f"PGC1：進度 {summary['enabled']}／{summary['denominator']}＝"
        f"{_pct_text(summary['percent'])}（每個方法算一次 "
        f"{summary['enabled_methods']}／{summary['denominator_methods']}＝"
        f"{_pct_text(summary['method_percent'])}）。"
    )
    forward_value = report.get("forward_forecast")
    forward = cast(dict[str, object], forward_value) if isinstance(forward_value, dict) else None
    if isinstance(forward, dict):
        lines.append("前瞻預測：")
        rows = cast(list[dict[str, object]], forward.get("lotteries", []))
        for row in rows:
            deadline = row.get("next_deadline_taipei") or "無每週期限"
            remaining = row.get("remaining") or "—"
            lines.append(
                f"  {row['label']}：{row['status']}；下次期限 {deadline}；剩餘 {remaining}；"
                f"未結算 {row['unsettled_count']} 筆；開獎資料落後 {row['draws_behind']} 期。"
            )
        commands = cast(dict[str, str], forward.get("commands", {}))
        if commands.get("preview"):
            lines.append(f"  預覽指令：{commands['preview']}")
        if commands.get("write_owner_only"):
            lines.append(f"  Owner 登記指令：{commands['write_owner_only']}")
    elif forward_value is not None:
        lines.append(f"前瞻預測：無法判斷（{forward_value}）")
    return "\n".join(lines)


def _pct_text(value: object) -> str:
    return "—" if value is None else f"{cast(float, value):.1f}%"


def collect_forward_forecast(
    main_root: Path,
    *,
    collector: Callable[[Path], dict[str, object]] | None = None,
) -> dict[str, object] | str:
    """Keep forecast failures visible without failing the main progress report."""
    try:
        if collector is None:
            from tools import msa_forecast_due

            collector = msa_forecast_due.collect_progress_summary
        return collector(main_root)
    except Exception as exc:
        return f"{type(exc).__name__}: {exc}"


def collect_report(repo_root: Path, *, with_ranking: bool = False) -> dict[str, object]:
    """Collect current source, formal inventory, and bounded pending manifests."""
    main_root = resolve_main_checkout_root(repo_root)
    lease = main_root / "data" / "databases" / "locks" / "replay-backfill.sqlite3.lease.json"
    if lease.exists():
        raise ImportInProgressError(
            f"正式庫目前正在匯入（租約存在：{lease}）；未讀取正式庫，請稍後重跑。"
        )
    main_commit = resolve_origin_main(repo_root)
    ensure_source_matches_origin_main(repo_root, main_commit)
    executable = executable_identities()
    exclusions, exclusion_entry_count = load_exclusions(
        repo_root / "config" / "ranking_coverage_exclusions.json"
    )
    configured_database = project_database_environment({}).get("LOTTOLAB_REPLAY_BACKFILL_DB")
    selected_database = project_database_environment(os.environ).get("LOTTOLAB_REPLAY_BACKFILL_DB")
    if configured_database is None or selected_database is None:
        raise ProgressError("找不到正式回放庫設定")
    source_database = Path(configured_database).resolve()
    database = Path(selected_database).resolve()
    if database != source_database and not is_task_owned_formal_clone(database, source_database):
        raise ProgressError("指定回放庫不是正式庫或本任務受管 APFS 複本")
    selection_ends = load_selection_ends()
    formal = read_formal_inventory(
        database,
        lease,
        selection_ends,
        cache_root=main_root / ".task-data" / "_scratch" / "msa-progress-cache",
    )
    source_statuses = load_source_statuses(repo_root / "config" / "strategy_source_parity.json")
    scratch_root = main_root / ".task-data" / "_scratch"
    manifest_paths = discover_manifests(scratch_root)
    manifest_stats = {
        path: (path.stat().st_size, path.stat().st_mtime_ns) for path in manifest_paths
    }
    stage_summaries = [
        inspect_stage_manifest(path, imported_run_ids=formal.imported_run_ids)
        for path in manifest_paths
    ]
    if lease.exists():
        raise ImportInProgressError(
            f"正式庫匯入租約在讀取期間出現（{lease}）；本次結果作廢，請重跑。"
        )
    try:
        database_metadata = database.stat()
    except OSError as exc:
        raise ProgressError(f"正式回放庫讀取後無法確認檔案狀態：{database}: {exc}") from exc
    database_stat = (
        database_metadata.st_dev,
        database_metadata.st_ino,
        database_metadata.st_size,
        database_metadata.st_mtime_ns,
    )
    if database_stat != formal.database_stat:
        raise ProgressError("正式回放庫在整段進度讀取期間有變動；本次結果作廢，請重跑。")
    ranking_snapshot: dict[str, object] | None = None
    if with_ranking:
        try:
            ranking_snapshot = read_official_full_ranked_identities(
                database,
                main_commit=main_commit,
            )
        except (OSError, RuntimeError, TypeError, ValueError, sqlite3.Error) as exc:
            ranking_snapshot = {
                "window": "FULL",
                "main_commit": main_commit,
                "lineage_verified": False,
                "ui_comparable": False,
                "status": f"UNKNOWN：{type(exc).__name__}: {exc}",
            }
        if lease.exists():
            raise ImportInProgressError(
                f"正式庫匯入租約在排行讀取期間出現（{lease}）；本次結果作廢，請重跑。"
            )
        try:
            database_metadata = database.stat()
        except OSError as exc:
            raise ProgressError(f"排行讀取後無法確認正式回放庫狀態：{database}: {exc}") from exc
        database_stat = (
            database_metadata.st_dev,
            database_metadata.st_ino,
            database_metadata.st_size,
            database_metadata.st_mtime_ns,
        )
        if database_stat != formal.database_stat:
            raise ProgressError("正式回放庫在排行讀取期間有變動；本次結果作廢，請重跑。")
    for path, before in manifest_stats.items():
        metadata = path.stat()
        if (metadata.st_size, metadata.st_mtime_ns) != before:
            raise ProgressError(f"待匯入清單在讀取期間有變動：{path}")
    cache_root = Path(os.environ.get(
        "MSA_FULL_RANK_CACHE_DIR", str(scratch_root / "msa-stage-full-rank-cache")
    )).resolve()
    if (
        not cache_root.is_relative_to(scratch_root.resolve())
        or cache_root == scratch_root.resolve()
    ):
        raise ProgressError("全期名次快取必須在專案 scratch 內")

    source_stats: dict[Path, tuple[int, int, int, int, int]] = {}

    def source_identity(source: Path) -> tuple[int, int, int, int, int]:
        metadata = source.stat()
        return (metadata.st_dev, metadata.st_ino, metadata.st_size,
                metadata.st_mtime_ns, metadata.st_ctime_ns)

    def inspect_pending(stage: StageSummary, session: RankCacheSession) -> tuple[StageRank, ...]:
        if stage.source_path is None or not stage.source_path.is_absolute():
            raise ValueError("清單缺少絕對暫存庫路徑")
        if stage.source_path.is_symlink():
            raise ValueError("暫存庫不能是符號連結")
        source = stage.source_path.resolve(strict=True)
        if not source.is_relative_to(scratch_root.resolve()) or source.parent != stage.path.parent:
            raise ValueError("暫存庫不在清單同一個 scratch 資料夾")
        identity = source_identity(source)
        result = session.inspect(source)
        if source_identity(source) != identity:
            raise ValueError("暫存庫在名次預測期間變動")
        source_stats[source] = identity
        return result

    try:
        with RankCacheSession(cache_root) as cache_session:
            rank_owners, rank_assessments, rank_errors = allocate_rank_credit(
                stage_summaries, executable - exclusions, formal.activated, formal.imported_run_ids,
                formal.unknown_run_ids, lambda stage: inspect_pending(stage, cache_session),
            )
    except (OSError, ValueError) as exc:
        raise ProgressError(f"全期名次預測失敗：{exc}") from exc
    for source, before in source_stats.items():
        if source_identity(source) != before:
            raise ProgressError(f"暫存庫在整段名次預測期間有變動：{source}")
    for path, before in manifest_stats.items():
        metadata = path.stat()
        if (metadata.st_size, metadata.st_mtime_ns) != before:
            raise ProgressError(f"待匯入清單在名次預測期間有變動：{path}")
    if lease.exists():
        raise ImportInProgressError("正式庫匯入租約在名次預測期間出現；本次結果作廢")
    after_rank = database.stat()
    if (after_rank.st_dev, after_rank.st_ino, after_rank.st_size, after_rank.st_mtime_ns) != (
        database_stat
    ):
        raise ProgressError("正式回放庫在名次預測期間有變動；本次結果作廢")
    report = build_report(
        main_commit=main_commit,
        executable=executable,
        exclusions=exclusions,
        exclusion_entry_count=exclusion_entry_count,
        enabled_from_database=formal.activated,
        imported_run_ids=formal.imported_run_ids,
        stage_summaries=stage_summaries,
        ranking_snapshot=ranking_snapshot,
        imported_identities_by_run=formal.imported_identities_by_run,
        partial_run_ids=formal.partial_run_ids,
        unknown_run_ids=formal.unknown_run_ids,
        source_statuses=source_statuses,
        rank_owners=rank_owners,
        rank_assessments=rank_assessments,
        rank_errors=rank_errors,
    )
    for section in ("pending_files", "issues"):
        entries = cast(list[dict[str, object]], report[section])
        for item in entries:
            try:
                item["file"] = Path(str(item["path"])).relative_to(scratch_root).as_posix()
            except ValueError:
                item["file"] = str(item["path"])
    return report


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="輸出 JSON 格式")
    parser.add_argument(
        "--with-ranking",
        action="store_true",
        help="另外計算完整排行快照（耗時較長）",
    )
    args = parser.parse_args(argv)
    repo_root = Path(__file__).resolve().parents[1]
    started = time.monotonic()
    try:
        report = collect_report(repo_root, with_ranking=args.with_ranking)
    except ImportInProgressError as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except ProgressError as exc:
        print(f"無法計算進度：{exc}", file=sys.stderr)
        return 1
    main_root = resolve_main_checkout_root(repo_root)
    report["forward_forecast"] = collect_forward_forecast(main_root)
    report["elapsed_seconds"] = round(time.monotonic() - started, 3)
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_text(report))
        print(f"來源：origin/main {cast(dict[str, object], report['strategy_source'])['commit']}")
        print(f"耗時：{report['elapsed_seconds']} 秒")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
