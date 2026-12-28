#!/usr/bin/env python3
# pyright: reportPrivateUsage=false, reportUnusedFunction=false
"""Read-only report of Replay strategy delivery status.

The default pass classifies registry identities from formal cells and the
official execution-lineage planners. ``--with-ranking`` additionally runs the
official ranking read for one lottery/window and confirms non-null rates.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
import subprocess
import sys
from collections import Counter, defaultdict
from collections.abc import Generator, Iterable, Mapping, Sequence
from contextlib import closing, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

from lottolab.application.holdout.promotion import DrawReadMode, draw_upper_bound
from lottolab.application.replay_strategy_inventory import load_replay_strategy_inventory
from lottolab.application.strategy_dispositions import alias_targets
from lottolab.domain.replay_strategy_inventory import ReplayStrategyInventoryItem
from lottolab.infrastructure.persistence.project_database_paths import (
    canonical_project_root,
    is_project_scratch_database_boundary,
)
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    resolve_execution_lineage_groups,
    verify_execution_lineage_schema,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    SQLiteBackfillStore,
    validate_database_path,
)
from tools.msa_merge_lineage_decisions import (
    ActivationCandidate,
    ActivationPlan,
    MultiVersionCohort,
    SkippedCohort,
    _manifest_covers_cohort,
    _selection_manifest_filter,
)
from tools.msa_ranking_acceptance import ranking_items

LOTTERIES = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
WINDOWS = ("FULL", "RECENT_50")
BUCKETS = (
    "DONE",
    "MULTI_VERSION",
    "NO_MANIFEST",
    "NO_BOUNDARY",
    "NO_CELLS",
    "NOT_EXECUTABLE",
    "ALIAS",
    "NO_RANKING_WINDOW",
    "UNRESOLVED_LINEAGE",
)

type JsonObject = dict[str, Any]
type StrategyKey = tuple[str, str, str]
type SelectedCell = tuple[StrategyKey, str, str]
type ChainEvidence = tuple[bool, str, str, str]

_CHAIN_STATUS_STREAM_SQL = (
    "SELECT r.run_id,r.created_at,c.lottery_type,c.strategy_id,c.strategy_version,"
    "c.execution_version,c.execution_status, "
    "CASE WHEN typeof(c.target_draw_id)='text' AND length(c.target_draw_id) IN (8,9) "
    "AND instr(c.target_draw_id,char(0))=0 AND c.target_draw_id NOT GLOB '*[^0-9]*' "
    "AND CAST(c.target_draw_id AS INTEGER) BETWEEN 1 AND json_extract(?, '$.' || c.lottery_type) "
    "THEN 1 ELSE 0 END "
    "FROM replay_backfill_runs AS r "
    "CROSS JOIN replay_backfill_run_cells AS rc "
    "JOIN replay_backfill_cells AS c ON c.cell_identity=rc.cell_identity "
    "WHERE rc.run_id=r.run_id ORDER BY r.run_id"
)
_ACTIVE_COMPLETE_CELL_COUNTS_SQL = (
    "SELECT c.lottery_type,c.strategy_id,c.strategy_version,c.execution_version,COUNT(*) "
    "FROM json_each(?) AS selected JOIN replay_backfill_cells AS c "
    "INDEXED BY sqlite_autoindex_replay_backfill_cells_2 "
    "ON c.lottery_type=json_extract(selected.value,'$[0]') "
    "AND c.strategy_id=json_extract(selected.value,'$[1]') "
    "AND c.strategy_version=json_extract(selected.value,'$[2]') "
    "AND c.execution_version=json_extract(selected.value,'$[3]') "
    "WHERE c.execution_status='COMPLETE' "
    "GROUP BY c.lottery_type,c.strategy_id,c.strategy_version,c.execution_version"
)


def _json_round_trip(value: object) -> JsonObject:
    normalized = json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))
    if not isinstance(normalized, dict):
        raise TypeError("delivery report must serialize to a JSON object")
    return cast(JsonObject, normalized)


def _identity(item: ReplayStrategyInventoryItem) -> StrategyKey:
    return (item.lottery_type.value, item.strategy_id, item.strategy_version or "")


def _is_alias(item: ReplayStrategyInventoryItem, alias_ids: set[tuple[str, str]]) -> bool:
    return (
        (item.lottery_type.value, item.strategy_id) in alias_ids
        or any(
            "ALIAS" in mapping.mapping_kind.upper()
            for mapping in item.alias_or_identity_mapping
        )
    )


def _is_executable(item: ReplayStrategyInventoryItem) -> bool:
    return item.backfill_runnable


def _read_only_connection(database: Path) -> sqlite3.Connection:
    connection = sqlite3.connect(f"{database.as_uri()}?mode=ro&immutable=1", uri=True)
    connection.execute("PRAGMA query_only=ON")
    connection.execute("BEGIN")
    return connection


def _formal_cell_summary(connection: sqlite3.Connection) -> dict[StrategyKey, dict[str, Any]]:
    rows = connection.execute(
        "SELECT lottery_type,strategy_id,strategy_version,COUNT(*),"
        "COUNT(DISTINCT execution_version),COUNT(DISTINCT target_draw_id),"
        "SUM(CASE WHEN execution_status='COMPLETE' THEN 1 ELSE 0 END) "
        "FROM replay_backfill_cells "
        "GROUP BY lottery_type,strategy_id,strategy_version"
    )
    result: dict[StrategyKey, dict[str, Any]] = {}
    for (
        lottery,
        strategy_id,
        version,
        cell_count,
        version_count,
        target_count,
        complete_count,
    ) in rows:
        key = (str(lottery), str(strategy_id), str(version))
        result[key] = {
            "cell_count": int(cell_count),
            "execution_version_count": int(version_count),
            "target_count": int(target_count),
            "complete_cell_count": int(complete_count or 0),
        }
    return result


def _active_complete_cell_counts(
    connection: sqlite3.Connection,
    active_versions: Mapping[StrategyKey, str],
) -> dict[StrategyKey, int]:
    """Count complete cells for all active versions using one indexed query."""
    result = {key: 0 for key in active_versions}
    if not active_versions:
        return result
    selected_json = json.dumps(
        [(*key, version) for key, version in sorted(active_versions.items())],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    for lottery, strategy_id, strategy_version, _execution_version, count in connection.execute(
        _ACTIVE_COMPLETE_CELL_COUNTS_SQL,
        (selected_json,),
    ):
        result[(str(lottery), str(strategy_id), str(strategy_version))] = int(count)
    return result


def _fast_single_version_activation_plan(
    connection: sqlite3.Connection,
    evidence_directory: Path,
    *,
    selection_bounds: dict[str, int] | None,
) -> ActivationPlan:
    """Plan the same activations without issuing one run-cell join per cohort."""
    verify_execution_lineage_schema(connection)
    versions_by_cohort: dict[StrategyKey, set[str]] = {}
    for lottery_type, strategy_id, strategy_version, execution_version in connection.execute(
        "SELECT lottery_type,strategy_id,strategy_version,execution_version "
        "FROM replay_backfill_cells "
        "GROUP BY lottery_type,strategy_id,strategy_version,execution_version "
        "ORDER BY lottery_type,strategy_id,strategy_version,execution_version"
    ):
        key = (str(lottery_type), str(strategy_id), str(strategy_version))
        versions_by_cohort.setdefault(key, set()).add(str(execution_version))

    existing = {
        (str(lottery_type), str(strategy_id), str(strategy_version))
        for lottery_type, strategy_id, strategy_version in connection.execute(
            "SELECT DISTINCT lottery_type,strategy_id,strategy_version "
            "FROM replay_backfill_execution_lineage"
        )
    }
    candidates: list[ActivationCandidate] = []
    multi_version: list[MultiVersionCohort] = []
    skipped: list[SkippedCohort] = []
    eligible_versions: dict[StrategyKey, str] = {}
    for key, raw_versions in sorted(versions_by_cohort.items()):
        versions = tuple(sorted(raw_versions))
        if len(versions) > 1:
            multi_version.append(MultiVersionCohort(key, versions))
            continue
        if key in existing:
            skipped.append(SkippedCohort(key, "EXISTING_LINEAGE_DECISION"))
            continue
        if len(versions) != 1:
            skipped.append(SkippedCohort(key, "NO_EXECUTION_VERSION"))
            continue
        if selection_bounds is not None and selection_bounds.get(key[0]) is None:
            skipped.append(SkippedCohort(key, "NO_EXPERIMENT_BOUNDARY"))
            continue
        eligible_versions[key] = versions[0]

    if not eligible_versions:
        return ActivationPlan(tuple(candidates), tuple(multi_version), tuple(skipped))

    selected_json = json.dumps(
        [(*key, execution_version) for key, execution_version in eligible_versions.items()],
        ensure_ascii=False,
        separators=(",", ":"),
    )
    cell_key_by_identity: dict[str, StrategyKey] = {
        str(cell_identity): (str(lottery), str(strategy_id), str(strategy_version))
        for cell_identity, lottery, strategy_id, strategy_version in connection.execute(
            "SELECT c.cell_identity,c.lottery_type,c.strategy_id,c.strategy_version "
            "FROM json_each(?) AS selected JOIN replay_backfill_cells c "
            "ON c.lottery_type=json_extract(selected.value,'$[0]') "
            "AND c.strategy_id=json_extract(selected.value,'$[1]') "
            "AND c.strategy_version=json_extract(selected.value,'$[2]') "
            "AND c.execution_version=json_extract(selected.value,'$[3]')",
            (selected_json,),
        )
    }
    run_ids_by_key: dict[StrategyKey, set[str]] = defaultdict(set)
    for run_id_value, cell_identity_value in connection.execute(
        "SELECT run_id,cell_identity FROM replay_backfill_run_cells ORDER BY run_id"
    ):
        run_id = str(run_id_value)
        key = cell_key_by_identity.get(str(cell_identity_value))
        if key is None:
            continue
        run_ids_by_key[key].add(run_id)

    run_ids_by_key_sorted = {
        key: sorted(run_ids_by_key.get(key, set())) for key in eligible_versions
    }
    next_run_index = {key: 0 for key in eligible_versions}
    pending = set(eligible_versions)
    manifest_cache: dict[str, str | None] = {}
    candidate_by_key: dict[StrategyKey, ActivationCandidate] = {}
    safe_manifest_filter: str | None = None
    safe_manifest_params: tuple[object, ...] = ()
    if selection_bounds is not None:
        manifest_filter = _selection_manifest_filter().removeprefix(" AND ")
        branches: list[str] = []
        params: list[object] = []
        for lottery, bound in selection_bounds.items():
            branches.append(
                "WHEN CASE WHEN json_valid(r.manifest_json) THEN "
                "json_extract(r.manifest_json,'$.lottery_type')=? ELSE 0 END "
                f"THEN ({manifest_filter})"
            )
            params.extend((lottery, bound, bound, bound))
        safe_manifest_filter = "CASE " + " ".join(branches) + " ELSE 0 END"
        safe_manifest_params = tuple(params)
    while pending:
        run_ids_by_round: dict[str, list[StrategyKey]] = defaultdict(list)
        exhausted: list[StrategyKey] = []
        for key in sorted(pending):
            index = next_run_index[key]
            run_ids = run_ids_by_key_sorted[key]
            if index >= len(run_ids):
                exhausted.append(key)
                continue
            run_ids_by_round[run_ids[index]].append(key)
            next_run_index[key] = index + 1
        for key in exhausted:
            pending.remove(key)
            skipped.append(SkippedCohort(key, "NO_MATCHING_RUN_MANIFEST"))
        uncached_run_ids = [
            run_id for run_id in run_ids_by_round if run_id not in manifest_cache
        ]
        for start in range(0, len(uncached_run_ids), 4096):
            run_id_batch = uncached_run_ids[start : start + 4096]
            run_ids_json = json.dumps(run_id_batch, separators=(",", ":"))
            found: set[str] = set()
            filter_sql = (
                " WHERE " + safe_manifest_filter
                if safe_manifest_filter is not None
                else ""
            )
            for run_id_value, manifest_value in connection.execute(
                "SELECT r.run_id,r.manifest_json FROM json_each(?) AS selected "
                "JOIN replay_backfill_runs r ON r.run_id=selected.value" + filter_sql,
                (run_ids_json, *safe_manifest_params),
            ):
                if isinstance(run_id_value, str) and isinstance(manifest_value, str):
                    manifest_cache[run_id_value] = manifest_value
                    found.add(run_id_value)
            for run_id in run_id_batch:
                if run_id not in found:
                    manifest_cache[run_id] = None
        for run_id, keys in run_ids_by_round.items():
            manifest_text = manifest_cache.get(run_id)
            if manifest_text is None:
                continue
            for key in keys:
                execution_version = eligible_versions[key]
                if not _manifest_covers_cohort(
                    manifest_text, run_id, key, execution_version
                ):
                    continue
                pending.remove(key)
                manifest_bytes = manifest_text.encode("utf-8")
                candidate_by_key[key] = ActivationCandidate(
                    cohort_key=key,
                    execution_version=execution_version,
                    run_id=run_id,
                    manifest_bytes=manifest_bytes,
                    source_path=evidence_directory
                    / f"run-manifest-{hashlib.sha256(run_id.encode('utf-8')).hexdigest()}.json",
                    source_sha256=hashlib.sha256(manifest_bytes).hexdigest(),
                )

    for key in sorted(candidate_by_key):
        candidates.append(candidate_by_key[key])
    skipped.sort(key=lambda item: item.cohort_key)
    return ActivationPlan(tuple(candidates), tuple(multi_version), tuple(skipped))


def _rankable_windows(
    connection: sqlite3.Connection,
    key: StrategyKey,
    execution_version: str | None,
) -> list[str]:
    """Return windows with a complete materialized run for the selected version.

    This is a cheap data-coverage check. The official ranking calculation is
    intentionally reserved for ``--with-ranking``.
    """
    return _rankable_windows_for_identities(connection, {key: execution_version})[key]


def _fast_chain_status(
    connection: sqlite3.Connection,
    activation_plan: ActivationPlan,
) -> tuple[set[StrategyKey], dict[StrategyKey, str]]:
    """Return report-visible chain status with batched safe-manifest reads."""
    versions_by_cohort = {
        cohort.cohort_key: cohort.execution_versions
        for cohort in activation_plan.multi_version_cohorts
    }
    if not versions_by_cohort:
        return set(), {}

    existing = {
        (str(lottery), str(strategy_id), str(strategy_version))
        for lottery, strategy_id, strategy_version in connection.execute(
            "SELECT DISTINCT lottery_type,strategy_id,strategy_version "
            "FROM replay_backfill_execution_lineage"
        )
        if (str(lottery), str(strategy_id), str(strategy_version)) in versions_by_cohort
    }
    skipped: dict[StrategyKey, str] = {
        key: "EXISTING_LINEAGE_DECISION" for key in existing
    }
    eligible_cohorts = set(versions_by_cohort) - existing
    if not eligible_cohorts:
        return set(), skipped

    bounds = {
        lottery: draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
        for lottery in {key[0] for key in eligible_cohorts}
    }
    bounds_json = json.dumps(bounds, separators=(",", ":"))
    latest_by_version: dict[tuple[StrategyKey, str], ChainEvidence] = {}

    def process_manifest_batch(
        run_batch: list[tuple[str, str, str, dict[tuple[StrategyKey, str], bool]]],
    ) -> None:
        batches_by_lottery: dict[
            str, list[tuple[str, str, dict[tuple[StrategyKey, str], bool]]]
        ] = defaultdict(list)
        for run_id, lottery, created_at, complete_by_version in run_batch:
            batches_by_lottery[lottery].append(
                (run_id, created_at, complete_by_version)
            )
        manifest_filter = _selection_manifest_filter()
        for lottery, rows in batches_by_lottery.items():
            run_ids_json = json.dumps([row[0] for row in rows], separators=(",", ":"))
            row_by_id = {row[0]: row for row in rows}
            bound = bounds[lottery]
            for run_id_value, manifest_value in connection.execute(
                "SELECT r.run_id,r.manifest_json FROM json_each(?) AS selected "
                "JOIN replay_backfill_runs AS r ON r.run_id=selected.value "
                "WHERE CASE WHEN json_valid(r.manifest_json) THEN "
                "json_extract(r.manifest_json,'$.lottery_type')=? ELSE 0 END"
                + manifest_filter,
                (run_ids_json, lottery, bound, bound, bound),
            ):
                if not isinstance(run_id_value, str) or not isinstance(manifest_value, str):
                    continue
                metadata = row_by_id.get(run_id_value)
                if metadata is None:
                    continue
                _run_id, created_at, complete_by_version = metadata
                for (key, execution_version), complete in complete_by_version.items():
                    if not _manifest_covers_cohort(
                        manifest_value, run_id_value, key, execution_version
                    ):
                        continue
                    evidence = (
                        complete,
                        created_at,
                        run_id_value,
                        manifest_value,
                    )
                    version_key = (key, execution_version)
                    previous = latest_by_version.get(version_key)
                    if previous is None or evidence[:3] > previous[:3]:
                        latest_by_version[version_key] = evidence

    pending_manifest_rows: list[
        tuple[str, str, str, dict[tuple[StrategyKey, str], bool]]
    ] = []
    def queue_run(
        run_id: str,
        created_at: str,
        in_window: bool,
        complete_by_version: dict[tuple[StrategyKey, str], bool],
    ) -> None:
        if not in_window or not complete_by_version:
            return
        lottery = next(iter(complete_by_version))[0][0]
        pending_manifest_rows.append(
            (run_id, lottery, created_at, complete_by_version)
        )
        if len(pending_manifest_rows) >= 512:
            process_manifest_batch(pending_manifest_rows)
            pending_manifest_rows.clear()

    current_run_id: str | None = None
    current_created_at = ""
    current_in_window = True
    current_complete_by_version: dict[tuple[StrategyKey, str], bool] = {}
    for cell_row in connection.execute(_CHAIN_STATUS_STREAM_SQL, (bounds_json,)):
        run_id = str(cell_row[0])
        if current_run_id != run_id:
            if current_run_id is not None:
                queue_run(
                    current_run_id,
                    current_created_at,
                    current_in_window,
                    current_complete_by_version,
                )
            current_run_id = run_id
            current_created_at = str(cell_row[1])
            current_in_window = True
            current_complete_by_version = {}
        key = cast(StrategyKey, tuple(str(value) for value in cell_row[2:5]))
        current_in_window = current_in_window and bool(cell_row[7])
        if key in eligible_cohorts:
            execution_version = str(cell_row[5])
            version_key = (key, execution_version)
            current_complete_by_version[version_key] = (
                current_complete_by_version.get(version_key, True)
                and cell_row[6] == "COMPLETE"
            )
    if current_run_id is not None:
        queue_run(
            current_run_id,
            current_created_at,
            current_in_window,
            current_complete_by_version,
        )
    if pending_manifest_rows:
        process_manifest_batch(pending_manifest_rows)

    candidate_keys: set[StrategyKey] = set()
    for key, versions in sorted(versions_by_cohort.items()):
        if key in existing:
            continue
        chosen = [
            (version, latest_by_version.get((key, version))) for version in versions
        ]
        if any(evidence is None for _version, evidence in chosen):
            skipped[key] = "NO_MATCHING_RUN_MANIFEST"
            continue
        complete_choices = [
            (version, cast(ChainEvidence, evidence)) for version, evidence in chosen
        ]
        ordered = sorted(
            complete_choices,
            key=lambda item: (item[1][0], item[1][1], item[1][2], item[0]),
        )
        last = ordered[-1][1]
        before = ordered[-2][1]
        if not last[0]:
            skipped[key] = "NO_COMPLETE_EXECUTION"
            continue
        if before[0] and (before[1], before[2]) == (last[1], last[2]):
            skipped[key] = "LATEST_COMPLETE_RUN_TIED"
            continue
        candidate_keys.add(key)
    return candidate_keys, skipped


def _rankable_windows_for_identities(
    connection: sqlite3.Connection,
    effective_versions: Mapping[StrategyKey, str | None],
) -> dict[StrategyKey, list[str]]:
    """Read active-version run coverage in one pass over run-cell links.

    ``replay_backfill_run_cells`` has no index beginning with ``cell_identity``.
    A per-strategy join therefore makes SQLite scan the full run-cell index for
    every registered identity. The row-value membership query below keeps that
    existing scan to one pass while retaining the same run, target, status, and
    numeric selection-bound predicates as the original query.
    """
    results: dict[StrategyKey, list[str]] = {key: [] for key in effective_versions}
    selected: list[tuple[str, str, str, str, int]] = []
    bounds: dict[str, int] = {}
    for key, execution_version in sorted(effective_versions.items()):
        if execution_version is None:
            continue
        if key[0] not in bounds:
            selection_bound = draw_upper_bound(key[0], DrawReadMode.EXPERIMENT)
            if selection_bound is None:
                continue
            bounds[key[0]] = selection_bound
        selected.append((*key, execution_version, bounds[key[0]]))
    if not selected:
        return results

    selected_json = json.dumps(selected, ensure_ascii=False, separators=(",", ":"))
    windows_by_key: dict[StrategyKey, set[str]] = defaultdict(set)
    cell_rows = connection.execute(
        "SELECT c.cell_identity,c.lottery_type,c.strategy_id,c.strategy_version,"
        "c.target_draw_id,c.execution_status "
        "FROM json_each(?) AS selected JOIN replay_backfill_cells c "
        "ON c.lottery_type=json_extract(selected.value,'$[0]') "
        "AND c.strategy_id=json_extract(selected.value,'$[1]') "
        "AND c.strategy_version=json_extract(selected.value,'$[2]') "
        "AND c.execution_version=json_extract(selected.value,'$[3]') "
        "WHERE CAST(c.target_draw_id AS INTEGER) <= json_extract(selected.value,'$[4]')",
        (selected_json,),
    )
    selected_cells: dict[str, SelectedCell] = {}
    for (
        cell_identity,
        lottery,
        strategy_id,
        strategy_version,
        target_draw_id,
        execution_status,
    ) in cell_rows:
        key = (str(lottery), str(strategy_id), str(strategy_version))
        selected_cells[str(cell_identity)] = (
            key,
            str(target_draw_id),
            str(execution_status),
        )

    batch: dict[str, list[str]] = {}

    def process_run_batch() -> None:
        if not batch:
            return
        run_ids_json = json.dumps(list(batch), ensure_ascii=False, separators=(",", ":"))
        targets_by_run: dict[str, set[tuple[str, str]]] = defaultdict(set)
        for lottery in sorted(bounds):
            bound = draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
            if bound is None:
                continue
            for run_id, target_draw_id in connection.execute(
                "SELECT r.run_id,t.target_draw_id "
                "FROM json_each(?) AS requested "
                "JOIN replay_backfill_runs r ON r.run_id=requested.value "
                "JOIN replay_backfill_targets t ON t.run_id=r.run_id "
                "WHERE t.lottery_type=? AND CAST(t.target_draw_id AS INTEGER) <= ?",
                (run_ids_json, lottery, bound),
            ):
                targets_by_run[str(run_id)].add((lottery, str(target_draw_id)))
        for run_id, cell_identities in batch.items():
            target_ids_by_key: dict[StrategyKey, set[str]] = defaultdict(set)
            complete_ids_by_key: dict[StrategyKey, set[str]] = defaultdict(set)
            cell_ids_by_key: dict[StrategyKey, set[str]] = defaultdict(set)
            target_rows = targets_by_run.get(run_id, set())
            for cell_identity in cell_identities:
                selected_cell = selected_cells[cell_identity]
                key, target_draw_id, execution_status = selected_cell
                if (key[0], target_draw_id) not in target_rows:
                    continue
                target_ids_by_key[key].add(target_draw_id)
                cell_ids_by_key[key].add(target_draw_id)
                if execution_status == "COMPLETE":
                    complete_ids_by_key[key].add(target_draw_id)
            for key, target_ids in target_ids_by_key.items():
                total = len(target_ids)
                if (
                    total > 0
                    and len(complete_ids_by_key[key]) == total
                    and len(cell_ids_by_key[key]) == total
                ):
                    windows_by_key[key].add("FULL")
                    if total >= 50:
                        windows_by_key[key].add("RECENT_50")
        batch.clear()

    current_run_id: str | None = None
    current_cell_ids: list[str] = []
    for run_id_value, cell_identity_value in connection.execute(
        "SELECT run_id,cell_identity FROM replay_backfill_run_cells ORDER BY run_id"
    ):
        run_id = str(run_id_value)
        if current_run_id is not None and run_id != current_run_id:
            if current_cell_ids:
                batch[current_run_id] = current_cell_ids
            if len(batch) >= 256:
                process_run_batch()
            current_cell_ids = []
        current_run_id = run_id
        cell_identity = str(cell_identity_value)
        if cell_identity in selected_cells:
            current_cell_ids.append(cell_identity)
    if current_run_id is not None and current_cell_ids:
        batch[current_run_id] = current_cell_ids
    process_run_batch()
    return {
        key: [window for window in WINDOWS if window in windows_by_key.get(key, set())]
        for key in results
    }


def _bucket_for(
    item: ReplayStrategyInventoryItem,
    *,
    alias: bool,
    cell_summary: dict[str, Any] | None,
    resolution: Any | None,
    single_skip_reason: str | None,
    rankable_windows: list[str],
) -> tuple[str, str]:
    if alias:
        return "ALIAS", "strategy is represented by an official ranking alias"
    if cell_summary is None:
        return "NO_CELLS", "no formal replay cells for this registered identity"
    if int(cell_summary["execution_version_count"]) > 1 and (
        resolution is None or getattr(resolution, "lineage_status", None) != "RESOLVED"
    ):
        return "MULTI_VERSION", "multiple execution versions have no resolved active chain"
    effective = getattr(resolution, "effective_execution_version", None)
    if getattr(resolution, "lineage_status", None) != "RESOLVED" or not isinstance(effective, str):
        reason_buckets = {
            "NO_MATCHING_RUN_MANIFEST": "NO_MANIFEST",
            "NO_EXPERIMENT_BOUNDARY": "NO_BOUNDARY",
        }
        reason_bucket = reason_buckets.get(single_skip_reason) if single_skip_reason else None
        if reason_bucket is not None:
            return reason_bucket, single_skip_reason or "lineage decision was skipped"
        return "UNRESOLVED_LINEAGE", getattr(resolution, "reason", "no active lineage decision")
    if rankable_windows:
        return "DONE", "active formal execution and complete ranking-window data are present"
    if not _is_executable(item):
        return "NOT_EXECUTABLE", item.execution_block_reason or item.execution_capability.value
    return "NO_RANKING_WINDOW", "active version has no complete FULL or RECENT_50 run"


def _origin_main_sha(repository: Path) -> str:
    result = subprocess.run(
        ["git", "-C", str(repository), "rev-parse", "refs/remotes/origin/main"],
        check=True,
        capture_output=True,
        text=True,
    )
    value = result.stdout.strip()
    if len(value) != 40:
        raise ValueError("origin/main did not resolve to a commit SHA")
    return value


def _check_paths(database: Path, output_directory: Path) -> tuple[Path, Path]:
    repository = canonical_project_root()
    resolved_database = validate_database_path(database.expanduser())
    if not resolved_database.is_file():
        raise FileNotFoundError(f"database copy does not exist: {resolved_database}")
    official_database = repository / "data" / "databases" / "replay-backfill.sqlite3"
    if resolved_database.resolve() == official_database.resolve():
        raise ValueError("refusing the formal replay database; pass a cp -c scratch copy")
    from lottolab.infrastructure.persistence.project_database_paths import (
        project_database_environment,
    )

    registered_database = project_database_environment({}).get("LOTTOLAB_REPLAY_BACKFILL_DB")
    if registered_database and Path(registered_database).resolve() == resolved_database.resolve():
        raise ValueError("refusing the registered formal replay database; pass a scratch copy")
    scratch_root = repository / ".task-data" / "_scratch"
    resolved_output = output_directory.expanduser().resolve()
    if (
        not resolved_output.is_relative_to(scratch_root)
        or "b649" in str(resolved_output).casefold()
        or any(part.casefold() == "lotterynew" for part in resolved_output.parts)
    ):
        raise ValueError("output directory must be under the approved project scratch root")
    if not is_project_scratch_database_boundary(
        resolved_output / "delivery-status.json", repository
    ):
        raise ValueError("output directory is not an approved project scratch location")
    return resolved_database, resolved_output


def _ranking_rows(database: Path, lottery: str, window: str) -> list[JsonObject]:
    store = _ImmutableSQLiteBackfillStore(database, read_only=True)
    return ranking_items(store, lottery, window)


class _ImmutableSQLiteBackfillStore(SQLiteBackfillStore):
    """Keep the official ranking reader on an immutable SQLite URI."""

    @contextmanager
    def _open_connection(
        self,
        database: Path,
        *,
        write: bool,
        verify_schema: bool = True,
    ) -> Generator[sqlite3.Connection]:
        if write:
            raise ValueError("immutable delivery-status reader is read-only")
        connection = sqlite3.connect(
            f"{database.as_uri()}?mode=ro&immutable=1",
            uri=True,
            timeout=5,
        )
        try:
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA query_only=ON")
            if verify_schema:
                SQLiteBackfillStore.verify_schema(connection)
            with connection:
                yield connection
        finally:
            connection.close()


def _summarize_statuses(statuses: list[JsonObject]) -> JsonObject:
    strategy_counts: dict[str, JsonObject] = {}
    for lottery in LOTTERIES:
        lottery_entries = [entry for entry in statuses if entry["lottery_type"] == lottery]
        counts = Counter(str(entry["bucket"]) for entry in lottery_entries)
        denominator = len(lottery_entries)
        done = counts.get("DONE", 0)
        strategy_counts[lottery] = {
            "done": done,
            "denominator": denominator,
            "completion_percent": None if denominator == 0 else round(100 * done / denominator, 4),
            "bucket_counts": {bucket: counts.get(bucket, 0) for bucket in BUCKETS},
        }
    total_counts = Counter(str(entry["bucket"]) for entry in statuses)
    total_done = total_counts.get("DONE", 0)
    total_denominator = len(statuses)
    strategy_counts["TOTAL"] = {
        "done": total_done,
        "denominator": total_denominator,
        "completion_percent": (
            None if total_denominator == 0 else round(100 * total_done / total_denominator, 4)
        ),
        "bucket_counts": {bucket: total_counts.get(bucket, 0) for bucket in BUCKETS},
    }
    return strategy_counts


def _apply_ranking_check(
    report: JsonObject,
    database: Path,
    lottery: str,
    window: str,
) -> JsonObject:
    if lottery not in LOTTERIES or window not in WINDOWS:
        raise ValueError("ranking check requires a supported lottery and window")
    from tools import msa_ranking_acceptance as ranking_acceptance

    cache_status = ranking_acceptance.exact_expectation_cache_status()
    ranking_acceptance._print_exact_expectation_cache_status(  # pyright: ignore[reportPrivateUsage]
        cache_status, warn_for_big_lotto=lottery == "BIG_LOTTO"
    )
    with ranking_acceptance.track_exact_expectation_cache_usage() as cache_usage:
        rows = _ranking_rows(database, lottery, window)
    final_cache_status = ranking_acceptance.exact_expectation_cache_result(
        cache_status, cache_usage
    )
    ranking_acceptance.print_exact_expectation_cache_usage(final_cache_status)
    rated_rows = [row for row in rows if row.get("rate") is not None]
    api_rate_keys = {
        (str(row.get("strategy_id", "")), str(row.get("strategy_version") or ""))
        for row in rated_rows
    }
    by_identity: dict[tuple[str, str], list[JsonObject]] = defaultdict(list)
    for row in rated_rows:
        by_identity[
            (str(row.get("strategy_id", "")), str(row.get("strategy_version") or ""))
        ].append(row)

    statuses = cast(list[JsonObject], report["strategies"])
    for entry in statuses:
        entry["bucket"] = entry.pop("pre_ranking_bucket", entry["bucket"])
        entry["reason"] = entry.pop("pre_ranking_reason", entry["reason"])
        for field in ("ranking_rate_status", "ranking_rate_values", "ranking_row_count"):
            entry.pop(field, None)
    checked = 0
    checked_with_rate = 0
    registry_with_rate = 0
    mismatches: list[JsonObject] = []
    for entry in statuses:
        if entry.get("lottery_type") != lottery:
            continue
        entry["pre_ranking_bucket"] = entry["bucket"]
        entry["pre_ranking_reason"] = entry["reason"]
        identity_key = (str(entry["strategy_id"]), str(entry["strategy_version"]))
        matching = by_identity.get(identity_key, [])
        active_version = entry.get("active_execution_version")
        if isinstance(active_version, str):
            matching = [
                row for row in matching if row.get("execution_version") == active_version
            ]
        rate_rows = matching
        has_rate = bool(rate_rows)
        entry["ranking_rate_status"] = "HAS_VALUE" if has_rate else "NULL_OR_ABSENT"
        entry["ranking_rate_values"] = [row["rate"] for row in rate_rows]
        entry["ranking_row_count"] = sum(
            1
            for row in rows
            if str(row.get("strategy_id", "")) == identity_key[0]
            and str(row.get("strategy_version") or "") == identity_key[1]
        )
        if has_rate:
            registry_with_rate += 1
        if entry["pre_ranking_bucket"] == "DONE":
            checked += 1
            if has_rate:
                checked_with_rate += 1
            else:
                entry["bucket"] = "NO_RANKING_WINDOW"
                entry["reason"] = f"{lottery}/{window} returned no non-null rate"
        elif has_rate:
            mismatches.append(
                {
                    "strategy_id": identity_key[0],
                    "strategy_version": identity_key[1],
                    "status_bucket": entry["pre_ranking_bucket"],
                    "reason": "ranking returned a non-null rate for a non-DONE registry identity",
                }
            )

    registered_keys = {
        (str(entry["strategy_id"]), str(entry["strategy_version"]))
        for entry in statuses
        if entry.get("lottery_type") == lottery
    }
    unregistered_api_rates = sorted(api_rate_keys - registered_keys)
    for strategy_id, strategy_version in unregistered_api_rates:
        mismatches.append(
            {
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "status_bucket": None,
                "reason": "ranking identity is absent from replay_strategy_inventory",
            }
        )
    report["ranking_check"] = {
        "requested": True,
        "checked_at": datetime.now(UTC).isoformat(timespec="seconds"),
        "lottery_type": lottery,
        "window": window,
        "exact_expectation_cache": final_cache_status,
        "checked_strategy_count": checked,
        "non_null_rate_count": checked_with_rate,
        "null_rate_count": checked - checked_with_rate,
        "ranking_row_count": len(rows),
        "api_non_null_rate_row_count": len(rated_rows),
        "api_non_null_rate_strategy_count": len(api_rate_keys),
        "registered_non_null_rate_strategy_count": registry_with_rate,
        "api_non_null_rate_strategies": [
            {"strategy_id": strategy_id, "strategy_version": strategy_version}
            for strategy_id, strategy_version in sorted(api_rate_keys)
        ],
        "unregistered_api_rate_strategy_count": len(unregistered_api_rates),
        "status_mismatch_count": len(mismatches),
        "status_mismatches": mismatches,
    }
    report["summary"] = _summarize_statuses(statuses)
    return _json_round_trip(report)


def build_report(
    database: Path,
    *,
    inventory: Iterable[ReplayStrategyInventoryItem] | None = None,
    selection_bounds: dict[str, int] | None = None,
    origin_sha: str = "TEST_ORIGIN_SHA",
    generated_at: str | None = None,
    with_ranking: bool = False,
    ranking_lottery: str | None = None,
    ranking_window: str | None = None,
) -> JsonObject:
    """Build a JSON-compatible report from one read-only SQLite snapshot."""
    db_path = database.expanduser().resolve(strict=True)
    if selection_bounds is None:
        selection_bounds = {}
        for lottery in LOTTERIES:
            upper_bound = draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
            if upper_bound is not None:
                selection_bounds[lottery] = upper_bound
    inventory_items = list(
        load_replay_strategy_inventory().items if inventory is None else inventory
    )
    database_stat = db_path.stat()
    evidence_directory = db_path.parent / "lineage-evidence"
    with closing(_read_only_connection(db_path)) as connection:
        verify_execution_lineage_schema(connection)
        activation_plan = _fast_single_version_activation_plan(
            connection, evidence_directory, selection_bounds=selection_bounds
        )
        chain_candidate_keys, chain_skip_by_key = _fast_chain_status(
            connection, activation_plan
        )
        resolutions = {
            resolution.cohort_key: resolution
            for resolution in resolve_execution_lineage_groups(connection)
        }
        cell_summaries = _formal_cell_summary(connection)
        active_versions: dict[StrategyKey, str] = {}
        for key in {_identity(item) for item in inventory_items}:
            if cell_summaries.get(key) is None:
                continue
            execution_version = getattr(
                resolutions.get(key), "effective_execution_version", None
            )
            if isinstance(execution_version, str):
                active_versions[key] = execution_version
        active_complete_counts = _active_complete_cell_counts(connection, active_versions)
        rankable_windows_by_key = _rankable_windows_for_identities(
            connection,
            {
                key: getattr(resolutions.get(key), "effective_execution_version", None)
                for key in {_identity(item) for item in inventory_items}
            },
        )
        multi_keys = {cohort.cohort_key for cohort in activation_plan.multi_version_cohorts}
        skip_by_key = {
            skipped.cohort_key: skipped.reason
            for skipped in activation_plan.skipped
        }
        alias_ids: set[tuple[str, str]] = set()
        for lottery in LOTTERIES:
            alias_ids.update((lottery, alias) for alias in alias_targets(lottery))

        statuses: list[JsonObject] = []
        for item in inventory_items:
            key = _identity(item)
            cell_summary = cell_summaries.get(key)
            resolution = resolutions.get(key)
            effective_version = getattr(resolution, "effective_execution_version", None)
            rankable_windows = rankable_windows_by_key[key]
            skip_reason = skip_by_key.get(key) or chain_skip_by_key.get(key)
            bucket, reason = _bucket_for(
                item,
                alias=_is_alias(item, alias_ids),
                cell_summary=cell_summary,
                resolution=resolution,
                single_skip_reason=skip_reason,
                rankable_windows=rankable_windows,
            )
            statuses.append(
                {
                    "lottery_type": key[0],
                    "strategy_id": key[1],
                    "strategy_version": key[2],
                    "display_name": item.display_name,
                    "bucket": bucket,
                    "reason": reason,
                    "execution_capability": item.execution_capability.value,
                    "backfill_runnable": item.backfill_runnable,
                    "formal_cell_count": 0 if cell_summary is None else cell_summary["cell_count"],
                    "execution_version_count": (
                        0 if cell_summary is None else cell_summary["execution_version_count"]
                    ),
                    "active_execution_version": effective_version,
                    "active_complete_cell_count": active_complete_counts.get(key, 0),
                    "rankable_windows": rankable_windows,
                    "lineage_status": getattr(resolution, "lineage_status", None),
                    "lineage_reason": getattr(resolution, "reason", None),
                    "lineage_skip_reason": skip_reason,
                    "multi_version_chain_candidate": key in chain_candidate_keys,
                    "multi_version_pending": key in multi_keys,
                }
            )

    skipped_rows = [
        {
            "lottery_type": skipped.cohort_key[0],
            "strategy_id": skipped.cohort_key[1],
            "strategy_version": skipped.cohort_key[2],
            "reason": skipped.reason,
        }
        for skipped in activation_plan.skipped
    ]
    by_reason: dict[str, int] = dict(sorted(Counter(row["reason"] for row in skipped_rows).items()))
    by_strategy: dict[str, int] = dict(
        sorted(Counter(str(row["strategy_id"]) for row in skipped_rows).items())
    )
    skipped_by_lottery: dict[str, JsonObject] = {}
    for lottery in LOTTERIES:
        lottery_rows = [row for row in skipped_rows if row["lottery_type"] == lottery]
        skipped_by_lottery[lottery] = {
            "count": len(lottery_rows),
            "by_reason": dict(sorted(Counter(row["reason"] for row in lottery_rows).items())),
            "by_strategy": dict(
                sorted(Counter(str(row["strategy_id"]) for row in lottery_rows).items())
            ),
        }

    report = {
        "schema_version": 1,
        "generated_at": generated_at or datetime.now(UTC).isoformat(timespec="seconds"),
        "origin_main_sha": origin_sha,
        "database": {
            "path": str(db_path),
            "size_bytes": database_stat.st_size,
            "mtime_epoch_seconds": database_stat.st_mtime,
        },
        "ranking_check": {
            "requested": False,
            "lottery_type": ranking_lottery if with_ranking else None,
            "window": ranking_window if with_ranking else None,
            "checked_strategy_count": 0,
            "non_null_rate_count": 0,
            "null_rate_count": 0,
            "api_non_null_rate_strategy_count": None,
        },
        "summary": _summarize_statuses(statuses),
        "strategies": statuses,
        "lineage": {
            "single_version_activation_candidates": len(activation_plan.candidates),
            "single_version_skipped_count": len(activation_plan.skipped),
            "multi_version_count": len(activation_plan.multi_version_cohorts),
            "multi_version_chain_candidates": len(chain_candidate_keys),
            "multi_version_chain_skipped_count": len(chain_skip_by_key),
            "multi_version_chain_skipped_by_reason": dict(
                sorted(Counter(chain_skip_by_key.values()).items())
            ),
        },
        "skipped_cohorts": {
            "count": len(skipped_rows),
            "by_reason": by_reason,
            "by_strategy": by_strategy,
            "by_lottery": skipped_by_lottery,
            "items": skipped_rows,
        },
    }
    normalized = _json_round_trip(report)
    if with_ranking:
        if ranking_lottery is None or ranking_window is None:
            raise ValueError("ranking lottery and window are required")
        return _apply_ranking_check(normalized, db_path, ranking_lottery, ranking_window)
    return normalized


def render_markdown(report: JsonObject) -> str:
    summary = cast(dict[str, JsonObject], report["summary"])
    lines = [
        "# Replay delivery status",
        "",
        f"Generated: `{report['generated_at']}`",
        f"Origin main: `{report['origin_main_sha']}`",
        f"Database: `{report['database']['path']}`",
        f"Database size: `{report['database']['size_bytes']:,}` bytes; "
        f"mtime: `{report['database']['mtime_epoch_seconds']}`",
        "",
        "## Completion",
        "",
        "| Lottery | DONE | Denominator | Completion | Bucket counts |",
        "|---|---:|---:|---:|---|",
    ]
    for lottery in (*LOTTERIES, "TOTAL"):
        row = summary[lottery]
        counts = cast(dict[str, int], row["bucket_counts"])
        count_text = ", ".join(f"{bucket} {counts[bucket]}" for bucket in BUCKETS if counts[bucket])
        percent = row["completion_percent"]
        lines.append(
            f"| {lottery} | {row['done']} | {row['denominator']} | "
            f"{percent if percent is not None else 'n/a'}% | {count_text or '—'} |"
        )
    ranking = cast(JsonObject, report["ranking_check"])
    lines.extend(
        [
            "",
            "## Ranking verification",
            "",
            (
                f"`{ranking['lottery_type']}/{ranking['window']}` returned "
                f"{ranking['ranking_row_count']} rows; "
                f"{ranking['api_non_null_rate_strategy_count']} strategies have a non-null rate. "
                f"Inventory matches: {ranking['registered_non_null_rate_strategy_count']}; "
                f"DONE candidates checked: {ranking['non_null_rate_count']}/"
                f"{ranking['checked_strategy_count']}; mismatches: "
                f"{ranking['status_mismatch_count']}."
                if ranking["requested"]
                else (
                    "Not run. Default classification uses complete active-run coverage; "
                    "the official ranking read is opt-in."
                )
            ),
            "",
            "## Single-version skipped cohorts",
            "",
        ]
    )
    skipped = cast(JsonObject, report["skipped_cohorts"])
    lines.append(f"Total: **{skipped['count']}**")
    lines.append("")
    by_reason = cast(dict[str, int], skipped["by_reason"])
    lines.append("### By reason")
    lines.append("")
    if by_reason:
        lines.extend(f"- `{reason}`: {count}" for reason, count in by_reason.items())
    else:
        lines.append("- None")
    lines.extend(["", "### By strategy", ""])
    by_strategy = cast(dict[str, int], skipped["by_strategy"])
    if by_strategy:
        lines.extend(f"- `{strategy}`: {count}" for strategy, count in by_strategy.items())
    else:
        lines.append("- None")
    lines.extend(["", "## Skipped reason by lottery", ""])
    per_lottery = cast(dict[str, JsonObject], skipped["by_lottery"])
    for lottery in LOTTERIES:
        counts = cast(dict[str, int], per_lottery[lottery]["by_reason"])
        lines.append(f"### {lottery}")
        lines.append("")
        lines.extend(
            [f"- `{reason}`: {count}" for reason, count in counts.items()] or ["- None"]
        )
        lines.append("")
    lines.extend(
        [
            "## Classification details",
            "",
            "See the JSON file for each registry identity, bucket, active execution version, "
            "coverage windows, and lineage reason.",
            "",
        ]
    )
    return "\n".join(lines)


def _parse_args(argv: Sequence[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db", type=Path, required=True, help="read-only APFS database copy"
    )
    parser.add_argument(
        "--out-dir", type=Path, required=True, help="approved scratch output directory"
    )
    parser.add_argument(
        "--with-ranking",
        action="store_true",
        help="verify actual non-null rate via official ranking read",
    )
    parser.add_argument(
        "--lottery", choices=LOTTERIES, help="ranking lottery (required with --with-ranking)"
    )
    parser.add_argument(
        "--window", choices=WINDOWS, help="ranking window (required with --with-ranking)"
    )
    args = parser.parse_args(argv)
    if args.with_ranking and (args.lottery is None or args.window is None):
        parser.error("--with-ranking requires both --lottery and --window")
    if not args.with_ranking and (args.lottery is not None or args.window is not None):
        parser.error("--lottery/--window are only valid with --with-ranking")
    return args


def load_cached_report(
    report_path: Path,
    database: Path,
    origin_sha: str,
) -> JsonObject | None:
    if not report_path.is_file():
        return None
    try:
        parsed: object = json.loads(report_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return None
    if not isinstance(parsed, dict):
        return None
    report = cast(JsonObject, parsed)
    raw_database_metadata = report.get("database")
    if not isinstance(raw_database_metadata, dict):
        return None
    database_metadata = cast(JsonObject, raw_database_metadata)
    current_stat = database.stat()
    if (
        database_metadata.get("path") != str(database.resolve())
        or database_metadata.get("size_bytes") != current_stat.st_size
        or database_metadata.get("mtime_epoch_seconds") != current_stat.st_mtime
        or report.get("origin_main_sha") != origin_sha
        or not isinstance(report.get("strategies"), list)
    ):
        return None
    return _json_round_trip(report)


def main(argv: Sequence[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        database, output_directory = _check_paths(args.db, args.out_dir)
        output_directory.mkdir(parents=True, exist_ok=True)
        json_path = output_directory / "delivery-status.json"
        markdown_path = output_directory / "delivery-status.md"
        origin_sha = _origin_main_sha(canonical_project_root())
        report = (
            load_cached_report(json_path, database, origin_sha)
            if args.with_ranking
            else None
        )
        if report is None:
            report = build_report(database, origin_sha=origin_sha)
        if args.with_ranking:
            assert args.lottery is not None and args.window is not None
            report = _apply_ranking_check(report, database, args.lottery, args.window)
        json_path.write_text(
            json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n",
            encoding="utf-8",
        )
        markdown_path.write_text(render_markdown(report), encoding="utf-8")
        print(f"JSON: {json_path}")
        print(f"Markdown: {markdown_path}")
        summary = cast(dict[str, JsonObject], report["summary"])
        for lottery in (*LOTTERIES, "TOTAL"):
            row = summary[lottery]
            print(
                f"{lottery}: DONE {row['done']}/{row['denominator']} "
                f"({row['completion_percent']}%) buckets={row['bucket_counts']}"
            )
        print(f"Skipped single-version cohorts: {report['skipped_cohorts']['count']}")
        if args.with_ranking:
            print(f"Ranking verification: {report['ranking_check']}")
    except (OSError, sqlite3.Error, subprocess.CalledProcessError, TypeError, ValueError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
