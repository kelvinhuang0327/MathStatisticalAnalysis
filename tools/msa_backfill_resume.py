#!/usr/bin/env python3
"""Plan or resume only the missing cells in an interrupted replay backfill.

The existing replay worker intentionally validates every selected cell. This
command narrows each replay invocation to target draws that have no stored cell
at all, so warmup and FAILED rows are never re-entered or retried.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import shlex
import sqlite3
import sys
from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import cast

from lottolab.application.historical_replay_adapters import ReplayStrategyBinding
from lottolab.application.holdout.promotion import DrawReadMode
from lottolab.application.native_replay_inventory import native_strategy_inventory
from lottolab.application.use_cases.replay_backfill import (
    BackfillSelection,
    JsonObject,
    ReplayBackfill,
    identity,
)
from lottolab.domain.draws import LotteryType
from lottolab.domain.historical_replay import ReplayDraw
from lottolab.infrastructure.persistence.project_database_paths import project_database_directory
from lottolab.infrastructure.persistence.replay_backfill_store import (
    BASE_TABLES,
    LEGACY_V1_SCHEMA_CHECKSUM,
    SCHEMA_CHECKSUM,
    SCHEMA_VERSION,
    TABLES_WITH_EXECUTION_LINEAGE,
    TABLES_WITH_LINEAGE,
    SQLiteBackfillStore,
    load_draw_snapshot,
    validate_database_path,
)
from lottolab.interfaces.cli import replay_backfill as replay_backfill_cli

if __package__:
    from .msa_biglotto_selection_batches import SCHEDULING_EXCLUSION_REASONS
    from .msa_main_freshness import check_official_tool_version
else:
    from msa_biglotto_selection_batches import (  # pyright: ignore[reportMissingTypeStubs]
        SCHEDULING_EXCLUSION_REASONS,
    )
    from msa_main_freshness import (  # pyright: ignore[reportMissingTypeStubs]
        check_official_tool_version,
    )


class ResumeError(ValueError):
    """A fail-closed resume validation or planning error."""


@dataclass(frozen=True)
class ResumeContext:
    lottery_type: LotteryType
    source_database: Path
    database: Path
    source_hash: str
    source_identity: str
    execution_version: str
    bindings: tuple[ReplayStrategyBinding, ...]
    worker: ReplayBackfill
    selection: BackfillSelection
    targets: tuple[ReplayDraw, ...]


@dataclass(frozen=True)
class ExistingCell:
    cell_identity: str
    strategy_id: str
    strategy_version: str
    execution_version: str
    dataset_identity: str
    target_draw_id: str
    execution_status: str
    payload: dict[str, object]
    manifests: tuple[dict[str, object], ...]


class _FixedRunStore:
    """Attach resumed cells to the full-range run manifest for row parity."""

    _RANKING_KEYS = (
        "rule",
        "rule_boundary_exclusive",
        "scorer_sha256",
        "prize_rule_version",
        "scorer_version",
    )

    def __init__(self, store: SQLiteBackfillStore, full_manifest: JsonObject) -> None:
        self._store = store
        self._full_manifest = full_manifest
        self._run_id: str | None = None

    def prepare(self, manifest: JsonObject) -> None:
        full: JsonObject = dict(self._full_manifest)
        for key in self._RANKING_KEYS:
            full.pop(key, None)
            if key in manifest:
                full[key] = manifest[key]
        full["run_id"] = identity({key: value for key, value in full.items() if key != "run_id"})
        self._store.prepare(full)
        self._run_id = str(full["run_id"])

    def lookup(self, cell_identity: str) -> JsonObject | None:
        return self._store.lookup(cell_identity)

    def lookup_many(self, cell_identities: tuple[str, ...]) -> dict[str, JsonObject]:
        return self._store.lookup_many(cell_identities)

    def lookup_many_by_unique_keys(
        self,
        keys: tuple[tuple[str, str, str, str, str, str], ...],
    ) -> dict[tuple[str, str, str, str, str, str], JsonObject]:
        return self._store.lookup_many_by_unique_keys(keys)

    def lookup_complete_by_logical_keys(
        self,
        keys: tuple[tuple[str, str, str, str], ...],
    ) -> dict[tuple[str, str, str, str], tuple[JsonObject, ...]]:
        return lookup_complete_for_resume(self._store, keys)

    def save_many(self, run_id: str, results: tuple[JsonObject, ...]) -> None:
        del run_id
        if self._run_id is None:
            raise ResumeError("full run manifest was not prepared before cell save")
        self._store.save_many(self._run_id, results)

    def save(self, run_id: str, result: JsonObject, *, attempted: bool = True) -> None:
        del attempted
        self.save_many(run_id, (result,))

    def summary(self, run_id: str) -> JsonObject:
        del run_id
        if self._run_id is None:
            raise ResumeError("full run manifest was not prepared before summary")
        return self._store.summary(self._run_id)


def lookup_complete_for_resume(
    store: SQLiteBackfillStore,
    keys: tuple[tuple[str, str, str, str], ...],
) -> dict[tuple[str, str, str, str], tuple[JsonObject, ...]]:
    """Use indexed strategy prefixes without changing replay execution identity.

    Keep the original path for repeated keys, whose batch multiplicity is part
    of the legacy method's observable behavior. Schema and payload validation
    here match that method, including optional lineage and legacy databases.
    """
    if not keys:
        return {}
    if len(set(keys)) != len(keys):
        return store.lookup_complete_by_logical_keys(keys)
    database = validate_database_path(store.database)
    if not database.exists() or database.stat().st_size == 0:
        return {}

    found: dict[tuple[str, str, str, str], list[JsonObject]] = {}
    connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=5)
    try:
        connection.execute("PRAGMA query_only=ON")
        connection.execute("BEGIN")
        tables = frozenset(
            cast(str, row[0])
            for row in connection.execute("SELECT name FROM sqlite_master WHERE type='table'")
        )
        if not tables:
            return {}
        legacy_tables = frozenset({
            "replay_backfill_schema", "replay_backfill_runs",
            "replay_backfill_cells", "replay_backfill_run_cells",
        })
        if tables not in (
            BASE_TABLES,
            TABLES_WITH_LINEAGE,
            TABLES_WITH_EXECUTION_LINEAGE,
            legacy_tables,
        ):
            raise ValueError("output must be a standalone replay backfill database")
        if tables in (
            TABLES_WITH_LINEAGE,
            TABLES_WITH_EXECUTION_LINEAGE,
        ):
            from lottolab.infrastructure.persistence.replay_backfill_lineage import (
                verify_cell_lineage_schema,
            )

            verify_cell_lineage_schema(connection)
        if tables == TABLES_WITH_EXECUTION_LINEAGE:
            from lottolab.infrastructure.persistence.replay_backfill_lineage import (
                verify_execution_lineage_schema,
            )

            verify_execution_lineage_schema(connection)
        schema_rows = connection.execute(
            "SELECT version,checksum FROM replay_backfill_schema"
        ).fetchall()
        if schema_rows not in (
            [(SCHEMA_VERSION, SCHEMA_CHECKSUM)],
            [(1, LEGACY_V1_SCHEMA_CHECKSUM)],
        ):
            raise ValueError("unsupported replay backfill schema")

        groups: dict[tuple[str, str, str], list[str]] = {}
        for lottery, strategy, version, target in keys:
            groups.setdefault((lottery, strategy, version), []).append(target)
        for (lottery, strategy, version), targets in groups.items():
            for offset in range(0, len(targets), 500):
                batch = targets[offset : offset + 500]
                placeholders = ",".join("?" for _ in batch)
                rows = connection.execute(
                    "SELECT lottery_type,strategy_id,strategy_version,target_draw_id,"
                    "execution_version,dataset_identity,payload_json FROM replay_backfill_cells "
                    "WHERE execution_status='COMPLETE' AND lottery_type=? AND strategy_id=? "
                    f"AND strategy_version=? AND target_draw_id IN ({placeholders})",
                    (lottery, strategy, version, *batch),
                )
                for row in rows:
                    key = cast(tuple[str, str, str, str], tuple(row[:4]))
                    decoded: object = json.loads(row[6])
                    payload = cast(JsonObject, decoded) if type(decoded) is dict else None
                    if payload is None or tuple(
                        payload.get(column)
                        for column in (
                            "lottery_type",
                            "strategy_id",
                            "strategy_version",
                            "target_draw_id",
                            "execution_version",
                            "dataset_identity",
                        )
                    ) != tuple(row[:6]):
                        raise ValueError("COMPLETE replay identity conflicts with stored payload")
                    found.setdefault(key, []).append(payload)
    finally:
        connection.close()
    return {key: tuple(results) for key, results in found.items()}


@dataclass(frozen=True)
class ResumeSegment:
    strategy_ids: tuple[str, ...]
    target_draws: tuple[ReplayDraw, ...]

    @property
    def start_date(self) -> date:
        return self.target_draws[0].draw_date

    @property
    def end_date(self) -> date:
        return self.target_draws[-1].draw_date


def _writer_lock_path(database: Path) -> Path:
    canonical_directory = project_database_directory()
    lock_directory = (
        canonical_directory / "locks"
        if database.is_relative_to(canonical_directory)
        else database.parent
    )
    return lock_directory / f"{database.name}.writer.lock"


def _assert_database_writer_available(database: Path) -> None:
    """Reject a database already being written without creating a lock file."""
    lock_path = _writer_lock_path(database)
    if not lock_path.exists():
        return
    if lock_path.is_symlink() or not lock_path.is_file():
        raise ResumeError(f"writer lock is not a regular file: {lock_path}")
    with lock_path.open("rb") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ResumeError(f"database is being written (writer lock held): {lock_path}") from exc
        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def build_resume_segments(
    target_draws: Sequence[ReplayDraw],
    missing_by_strategy: Mapping[str, set[str]],
) -> tuple[ResumeSegment, ...]:
    """Group adjacent target draws with the same set of missing strategies."""
    ordered_draws = tuple(sorted(target_draws, key=lambda draw: draw.sort_key))
    segments: list[ResumeSegment] = []
    current_strategies: tuple[str, ...] = ()
    current_draws: list[ReplayDraw] = []

    def flush() -> None:
        nonlocal current_strategies, current_draws
        if current_draws:
            segments.append(ResumeSegment(current_strategies, tuple(current_draws)))
        current_strategies = ()
        current_draws = []

    for draw in ordered_draws:
        active = tuple(
            sorted(
                strategy_id
                for strategy_id, missing_draw_ids in missing_by_strategy.items()
                if draw.draw_number in missing_draw_ids
            )
        )
        if not active:
            flush()
        elif active == current_strategies:
            current_draws.append(draw)
        else:
            flush()
            current_strategies = active
            current_draws = [draw]
    flush()
    return tuple(segments)


def _selection_from_args(args: argparse.Namespace) -> BackfillSelection:
    has_dates = args.start_date is not None or args.end_date is not None
    if sum((bool(args.all_draws), args.latest is not None, has_dates)) != 1:
        raise ResumeError("choose exactly one of --all-draws, --latest, or both date bounds")
    if has_dates and (args.start_date is None or args.end_date is None):
        raise ResumeError("date selection requires both --start-date and --end-date")
    if args.all_draws:
        return BackfillSelection(all_draws=True)
    if args.latest is not None:
        return BackfillSelection(latest=args.latest)
    return BackfillSelection(start_date=args.start_date, end_date=args.end_date)


def _build_contexts(
    *,
    lottery_type: LotteryType,
    source_database: Path,
    database: Path,
    strategy_ids: tuple[str, ...],
    selection: BackfillSelection,
    weighted_subset_cohort_csv: Path | None,
) -> tuple[ResumeContext, ...]:
    bindings, accounts = native_strategy_inventory(
        lottery_type,
        include_explicit_k5_research=True,
    )
    by_id = {binding.strategy.strategy_id: binding for binding in bindings}
    if len(set(strategy_ids)) != len(strategy_ids):
        raise ResumeError("duplicate strategy ID")
    unknown = [strategy_id for strategy_id in strategy_ids if strategy_id not in by_id]
    if unknown:
        raise ResumeError(f"requested strategy unavailable; inspect --inventory: {unknown}")
    blocked = [
        strategy_id
        for strategy_id in strategy_ids
        if accounts[strategy_id].get("status") == "BLOCKED"
    ]
    if blocked:
        raise ResumeError(f"strategy binding failures; refusing resume: {blocked}")

    before_source_hash = replay_backfill_cli.source_database_hash(source_database)
    draws = load_draw_snapshot(
        source_database,
        lottery_type,
        mode=DrawReadMode.EXPERIMENT,
    )
    provenance = replay_backfill_cli.source_history_provenance(
        source_database,
        lottery_type,
        before_source_hash,
        mode=DrawReadMode.EXPERIMENT,
    )
    if replay_backfill_cli.source_database_hash(source_database) != before_source_hash:
        raise ResumeError("source data identity changed while the source snapshot was read")

    selected = tuple(by_id[strategy_id] for strategy_id in strategy_ids)
    weighted_ids = {
        binding.strategy.strategy_id
        for binding in selected
        if replay_backfill_cli.requires_weighted_subset_cohort(binding.strategy.strategy_id)
    }
    if weighted_ids and weighted_subset_cohort_csv is None:
        raise ResumeError("weighted-subset replay requires --weighted-subset-cohort-csv")
    if not weighted_ids and weighted_subset_cohort_csv is not None:
        raise ResumeError(
            "--weighted-subset-cohort-csv is only valid for weighted-subset replay"
        )
    weighted_draws: tuple[ReplayDraw, ...] = ()
    if weighted_ids:
        assert weighted_subset_cohort_csv is not None
        weighted_draws = replay_backfill_cli.weighted_subset_cohort(
            draws, weighted_subset_cohort_csv
        )

    execution_version = replay_backfill_cli.execution_source_identity()
    source_identity = f"{source_database.resolve()}#{before_source_hash}"
    contexts: list[ResumeContext] = []
    groups: tuple[
        tuple[tuple[ReplayStrategyBinding, ...], tuple[ReplayDraw, ...], dict[str, object]], ...
    ] = (
        (
            tuple(
                binding
                for binding in selected
                if binding.strategy.strategy_id not in weighted_ids
            ),
            draws,
            provenance,
        ),
        (
            tuple(
                binding
                for binding in selected
                if binding.strategy.strategy_id in weighted_ids
            ),
            weighted_draws,
            replay_backfill_cli.weighted_subset_provenance(provenance)
            if weighted_ids
            else {},
        ),
    )
    for group_bindings, group_draws, group_provenance in groups:
        if not group_bindings:
            continue
        group_selection = selection
        is_weighted_group = group_bindings[0].strategy.strategy_id in weighted_ids
        if selection.all_draws and weighted_ids and is_weighted_group:
            # Weighted-subset strategies have 878 history draws followed by 439
            # evaluation draws. "All periods" means all eligible evaluation targets.
            eligible_draws = cast(tuple[ReplayDraw, ...], group_draws)[878:]
            if not eligible_draws:
                raise ResumeError("weighted-subset cohort has no evaluation targets")
            group_selection = BackfillSelection(
                start_date=eligible_draws[0].draw_date,
                end_date=eligible_draws[-1].draw_date,
            )
        worker_sources: dict[str, object] = {
            binding.strategy.strategy_id: {
                **accounts[binding.strategy.strategy_id],
                "source_history_provenance": group_provenance,
            }
            for binding in group_bindings
        }
        worker = ReplayBackfill(
            adapter=replay_backfill_cli.build_adapter(
                lottery_type,
                group_bindings,
            ),
            strategies=tuple(binding.strategy for binding in group_bindings),
            draws=group_draws,
            source_identity=source_identity,
            store=SQLiteBackfillStore(database, read_only=True),
            execution_version=execution_version,
            source_hash=before_source_hash,
            strategy_sources=worker_sources,
            source_history_provenance_status=str(group_provenance["status"]),
        )
        try:
            targets = group_selection.select(worker.draws)
            worker.manifest(group_selection)
        except ValueError as exc:
            raise ResumeError(str(exc)) from exc
        contexts.append(
            ResumeContext(
                lottery_type,
                source_database,
                database,
                before_source_hash,
                source_identity,
                execution_version,
                group_bindings,
                worker,
                group_selection,
                targets,
            )
        )
    if replay_backfill_cli.source_database_hash(source_database) != before_source_hash:
        raise ResumeError("source data identity changed while resume plan was built")
    if replay_backfill_cli.execution_source_identity() != execution_version:
        raise ResumeError("program identity changed while resume plan was built")
    return tuple(contexts)


_RUN_CELL_SELECT = "SELECT run_id,cell_identity FROM replay_backfill_run_cells"
_MAX_RUN_CELL_FILTER_BYTES = 16 * 1024 * 1024


def _run_cell_rows(
    connection: sqlite3.Connection, wanted_ids: Collection[str]
) -> sqlite3.Cursor:
    """Filter in SQLite when bounded, falling back to one unfiltered scan.

    The conservative estimate covers JSON's worst-case Unicode escaping and
    keeps the serialized filter bounded. Non-text values are returned too:
    the caller retains its historical ``str(value)`` membership check, even
    for a malformed SQLite row whose stored value is a blob.
    """
    if not wanted_ids:
        return connection.execute(_RUN_CELL_SELECT + " WHERE 0")
    budget = min(_MAX_RUN_CELL_FILTER_BYTES, connection.getlimit(sqlite3.SQLITE_LIMIT_LENGTH)) - 2
    for cell_id in wanted_ids:
        budget -= 12 * len(cell_id) + 3
        if budget < 1:
            return connection.execute(_RUN_CELL_SELECT)
    normalized = json.loads(json.dumps(list(wanted_ids), ensure_ascii=True, separators=(",", ":")))
    encoded = json.dumps(normalized, ensure_ascii=True, separators=(",", ":"))
    try:
        return connection.execute(
            _RUN_CELL_SELECT
            + " WHERE typeof(cell_identity) <> 'text' "
            "OR cell_identity IN (SELECT value FROM json_each(?))",
            (encoded,),
        )
    except sqlite3.OperationalError as exc:
        if str(exc) != "no such table: json_each":
            raise
        return connection.execute(_RUN_CELL_SELECT)


def _load_existing_cells(context: ResumeContext) -> dict[tuple[str, str], ExistingCell]:
    database = context.database
    if not database.exists() or database.stat().st_size == 0:
        return {}
    store = SQLiteBackfillStore(database, read_only=True)
    targets_by_chunk = tuple(
        context.targets[offset : offset + 400] for offset in range(0, len(context.targets), 400)
    )
    found: dict[tuple[str, str], ExistingCell] = {}
    cells_by_identity: dict[str, ExistingCell] = {}
    with store.read_connection() as connection:
        for binding in context.bindings:
            strategy_id = binding.strategy.strategy_id
            for target_chunk in targets_by_chunk:
                if not target_chunk:
                    continue
                draw_ids = tuple(draw.draw_number for draw in target_chunk)
                placeholders = ",".join("?" for _ in draw_ids)
                rows = connection.execute(
                    "SELECT c.cell_identity,c.strategy_id,c.strategy_version,"
                    "c.execution_version,c.dataset_identity,c.target_draw_id,"
                    "c.execution_status,c.payload_json "
                    "FROM replay_backfill_cells AS c "
                    "WHERE c.lottery_type=? AND c.strategy_id=? "
                    f"AND c.target_draw_id IN ({placeholders})",
                    (context.lottery_type.value, strategy_id, *draw_ids),
                ).fetchall()
                for row in rows:
                    cell_id = str(row[0])
                    payload_value = json.loads(str(row[7]))
                    if not isinstance(payload_value, dict):
                        raise ResumeError(f"stored cell payload is malformed: {cell_id}")
                    payload_object = cast(dict[str, object], payload_value)
                    existing = ExistingCell(
                        cell_id,
                        str(row[1]),
                        str(row[2]),
                        str(row[3]),
                        str(row[4]),
                        str(row[5]),
                        str(row[6]),
                        {"strategy_fingerprint": payload_object.get("strategy_fingerprint")},
                        (),
                    )
                    key = (strategy_id, existing.target_draw_id)
                    previous = found.get(key)
                    if previous is not None and previous.cell_identity != existing.cell_identity:
                        raise ResumeError(
                            "multiple stored cells share a requested strategy and target: "
                            f"strategy_id={strategy_id!r}, "
                            f"target_draw_id={existing.target_draw_id!r}"
                        )
                    found[key] = existing
                    cells_by_identity[cell_id] = existing

        if cells_by_identity:
            run_ids_by_cell: dict[str, list[str]] = {}
            # The primary key starts with run_id. Scan once, filtering in
            # SQLite when possible, and verify membership again in Python.
            for raw_run_id, raw_cell_id in _run_cell_rows(connection, cells_by_identity.keys()):
                cell_id = str(raw_cell_id)
                if cell_id in cells_by_identity:
                    run_ids_by_cell.setdefault(cell_id, []).append(str(raw_run_id))

            manifests_by_run: dict[str, dict[str, object]] = {}
            requested_strategy_ids = {
                binding.strategy.strategy_id for binding in context.bindings
            }
            run_ids = sorted({run_id for ids in run_ids_by_cell.values() for run_id in ids})
            for offset in range(0, len(run_ids), 400):
                run_chunk = run_ids[offset : offset + 400]
                placeholders = ",".join("?" for _ in run_chunk)
                manifest_rows = connection.execute(
                    "SELECT run_id,manifest_json FROM replay_backfill_runs "
                    f"WHERE run_id IN ({placeholders})",
                    run_chunk,
                )
                for raw_run_id, raw_manifest in manifest_rows:
                    decoded = json.loads(str(raw_manifest))
                    if not isinstance(decoded, dict):
                        raise ResumeError(f"stored run manifest is malformed: {raw_run_id}")
                    manifests_by_run[str(raw_run_id)] = _compact_manifest_identity(
                        cast(dict[str, object], decoded), requested_strategy_ids
                    )

            missing_runs = set(run_ids) - manifests_by_run.keys()
            if missing_runs:
                raise ResumeError(
                    f"stored cell references missing run manifest: {sorted(missing_runs)!r}"
                )

            for key, existing in tuple(found.items()):
                manifests = tuple(
                    manifests_by_run[run_id]
                    for run_id in run_ids_by_cell.get(existing.cell_identity, ())
                )
                found[key] = ExistingCell(
                    existing.cell_identity,
                    existing.strategy_id,
                    existing.strategy_version,
                    existing.execution_version,
                    existing.dataset_identity,
                    existing.target_draw_id,
                    existing.execution_status,
                    existing.payload,
                    manifests,
                )
    return found


def _compact_manifest_identity(
    manifest: dict[str, object], requested_strategy_ids: set[str]
) -> dict[str, object]:
    """Keep only fields read by existing-cell identity validation."""
    raw_strategies = manifest.get("strategies")
    compact_strategies: list[dict[str, object]] = []
    if isinstance(raw_strategies, list):
        for raw_strategy in cast(list[object], raw_strategies):
            if not isinstance(raw_strategy, dict):
                continue
            strategy = cast(dict[str, object], raw_strategy)
            strategy_id = strategy.get("strategy_id")
            if isinstance(strategy_id, str) and strategy_id in requested_strategy_ids:
                compact_strategies.append(
                    {
                        "strategy_id": strategy_id,
                        "strategy_version": strategy.get("strategy_version"),
                        "fingerprint": strategy.get("fingerprint"),
                    }
                )
    return {
        "execution_version": manifest.get("execution_version"),
        "source_hash": manifest.get("source_hash"),
        "source_locator": manifest.get("source_locator"),
        "dataset_identity": manifest.get("dataset_identity"),
        "strategies": compact_strategies,
    }


def _manifest_strategy(
    manifest: dict[str, object], strategy_id: str
) -> dict[str, object] | None:
    strategies = manifest.get("strategies")
    if not isinstance(strategies, list):
        return None
    for raw_strategy in cast(list[object], strategies):
        if isinstance(raw_strategy, dict):
            strategy = cast(dict[str, object], raw_strategy)
            if strategy.get("strategy_id") == strategy_id:
                return strategy
    return None


def _validate_existing_identities(
    context: ResumeContext,
    existing_by_key: Mapping[tuple[str, str], ExistingCell],
) -> None:
    bindings = {binding.strategy.strategy_id: binding for binding in context.bindings}
    for (strategy_id, target_draw_id), existing in existing_by_key.items():
        binding = bindings[strategy_id]
        strategy = binding.strategy
        if existing.strategy_version != strategy.strategy_version:
            raise ResumeError(
                "strategy version mismatch for "
                f"{strategy_id}@{target_draw_id}: stored={existing.strategy_version!r}, "
                f"current={strategy.strategy_version!r}"
            )
        if existing.execution_version != context.execution_version:
            raise ResumeError(
                "program identity mismatch for "
                f"{strategy_id}@{target_draw_id}: stored={existing.execution_version}, "
                f"current={context.execution_version}"
            )
        if existing.dataset_identity != context.worker.dataset_identity:
            raise ResumeError(
                "source data identity mismatch for "
                f"{strategy_id}@{target_draw_id}: stored dataset identity differs"
            )
        if existing.payload.get("strategy_fingerprint") != strategy.fingerprint:
            raise ResumeError(
                "strategy version/fingerprint mismatch for "
                f"{strategy_id}@{target_draw_id}"
            )
        if not existing.manifests:
            raise ResumeError(
                f"stored cell has no run manifest for identity validation: {existing.cell_identity}"
            )
        for manifest in existing.manifests:
            if manifest.get("execution_version") != context.execution_version:
                raise ResumeError(
                    "program identity mismatch in stored run manifest for "
                    f"{strategy_id}@{target_draw_id}"
                )
            if (
                manifest.get("source_hash") != context.source_hash
                or manifest.get("source_locator") != context.source_identity
                or manifest.get("dataset_identity") != context.worker.dataset_identity
            ):
                raise ResumeError(
                    "source data identity mismatch in stored run manifest for "
                    f"{strategy_id}@{target_draw_id}"
                )
            manifest_strategy = _manifest_strategy(manifest, strategy_id)
            if (
                manifest_strategy is None
                or manifest_strategy.get("strategy_version") != strategy.strategy_version
                or manifest_strategy.get("fingerprint") != strategy.fingerprint
            ):
                raise ResumeError(
                    "strategy version/fingerprint mismatch in stored run manifest for "
                    f"{strategy_id}@{target_draw_id}"
                )


def _validate_existing_run_manifests(context: ResumeContext) -> None:
    """Validate overlapping run records even if a crash saved no cell yet."""
    if not context.database.exists() or context.database.stat().st_size == 0:
        return
    store = SQLiteBackfillStore(context.database, read_only=True)
    target_ids = {draw.draw_number for draw in context.targets}
    bindings = {binding.strategy.strategy_id: binding for binding in context.bindings}
    with store.read_connection() as connection:
        rows = connection.execute("SELECT manifest_json FROM replay_backfill_runs")
        for (raw_manifest,) in rows:
            decoded = json.loads(str(raw_manifest))
            if not isinstance(decoded, dict):
                raise ResumeError("stored run manifest is malformed")
            manifest = cast(dict[str, object], decoded)
            if manifest.get("lottery_type") != context.lottery_type.value:
                continue
            raw_targets = manifest.get("target_draw_ids")
            stored_target_ids: set[str] = set()
            if isinstance(raw_targets, list):
                for raw_draw_id in cast(list[object], raw_targets):
                    if isinstance(raw_draw_id, str):
                        stored_target_ids.add(raw_draw_id)
            else:
                targets = manifest.get("targets")
                if isinstance(targets, list):
                    for raw_target in cast(list[object], targets):
                        if isinstance(raw_target, dict):
                            target = cast(dict[str, object], raw_target)
                            draw_id = target.get("draw_number")
                            if isinstance(draw_id, str):
                                stored_target_ids.add(draw_id)
            if not target_ids.intersection(stored_target_ids):
                continue
            strategies = manifest.get("strategies")
            if not isinstance(strategies, list):
                continue
            for raw_strategy in cast(list[object], strategies):
                if not isinstance(raw_strategy, dict):
                    continue
                stored_strategy = cast(dict[str, object], raw_strategy)
                strategy_id = stored_strategy.get("strategy_id")
                if not isinstance(strategy_id, str) or strategy_id not in bindings:
                    continue
                strategy = bindings[strategy_id].strategy
                if manifest.get("execution_version") != context.execution_version:
                    raise ResumeError(
                        "program identity mismatch in overlapping stored run manifest for "
                        f"{strategy_id}"
                    )
                if (
                    manifest.get("source_hash") != context.source_hash
                    or manifest.get("source_locator") != context.source_identity
                    or manifest.get("dataset_identity") != context.worker.dataset_identity
                ):
                    raise ResumeError(
                        "source data identity mismatch in overlapping stored run manifest for "
                        f"{strategy_id}"
                    )
                if (
                    stored_strategy.get("strategy_version") != strategy.strategy_version
                    or stored_strategy.get("fingerprint") != strategy.fingerprint
                ):
                    raise ResumeError(
                        "strategy version mismatch or fingerprint mismatch in overlapping stored "
                        "run manifest for "
                        f"{strategy_id}"
                    )


def _command_for_segment(
    context: ResumeContext,
    segment: ResumeSegment,
    *,
    weighted_subset_cohort_csv: Path | None,
) -> str:
    argv = [
        sys.executable,
        "-m",
        "lottolab.interfaces.cli.replay_backfill",
        "--lottery-type",
        context.lottery_type.value,
        "--source-database",
        str(context.source_database),
        "--database",
        str(context.database),
        "--read-mode",
        DrawReadMode.EXPERIMENT.value,
    ]
    for strategy_id in segment.strategy_ids:
        argv.extend(("--strategy-id", strategy_id))
    if weighted_subset_cohort_csv is not None:
        argv.extend(("--weighted-subset-cohort-csv", str(weighted_subset_cohort_csv)))
    argv.extend(("--start-date", segment.start_date.isoformat()))
    argv.extend(("--end-date", segment.end_date.isoformat()))
    pythonpath = os.environ.get("PYTHONPATH", "")
    environment_prefix = f"PYTHONPATH={shlex.quote(pythonpath)} " if pythonpath else ""
    return environment_prefix + shlex.join(argv)


def _segment_records(
    contexts: Sequence[ResumeContext],
    existing_by_context: Sequence[Mapping[tuple[str, str], ExistingCell]],
    *,
    weighted_subset_cohort_csv: Path | None,
) -> tuple[list[dict[str, object]], list[tuple[ResumeContext, ResumeSegment]]]:
    records: list[dict[str, object]] = []
    executable: list[tuple[ResumeContext, ResumeSegment]] = []
    for context, existing_by_key in zip(contexts, existing_by_context, strict=True):
        missing = {
            binding.strategy.strategy_id: {
                draw.draw_number
                for draw in context.targets
                if (binding.strategy.strategy_id, draw.draw_number) not in existing_by_key
            }
            for binding in context.bindings
        }
        segments = build_resume_segments(context.targets, missing)
        for segment in segments:
            command = _command_for_segment(
                context,
                segment,
                weighted_subset_cohort_csv=weighted_subset_cohort_csv,
            )
            records.append(
                {
                    "strategy_count": len(segment.strategy_ids),
                    "strategy_ids": list(segment.strategy_ids),
                    "period_count": len(segment.target_draws),
                    "target_draw_ids": [draw.draw_number for draw in segment.target_draws],
                    "start_date": segment.start_date.isoformat(),
                    "end_date": segment.end_date.isoformat(),
                    "command": command,
                }
            )
            executable.append((context, segment))
    return records, executable


def _summary(
    contexts: Sequence[ResumeContext],
    existing_by_context: Sequence[Mapping[tuple[str, str], ExistingCell]],
) -> dict[str, object]:
    expected = sum(len(context.bindings) * len(context.targets) for context in contexts)
    actual_cells: dict[str, ExistingCell] = {}
    for context, existing_by_key in zip(contexts, existing_by_context, strict=True):
        for binding in context.bindings:
            strategy_id = binding.strategy.strategy_id
            for draw in context.targets:
                existing = existing_by_key.get((strategy_id, draw.draw_number))
                if existing is not None:
                    actual_cells[existing.cell_identity] = existing
    status_counts = Counter(cell.execution_status for cell in actual_cells.values())
    missing = expected - len(actual_cells)
    failed = sorted(
        cell.cell_identity
        for cell in actual_cells.values()
        if cell.execution_status in {"FAILED", "MISSING", "PARTIAL", "ARTIFACT_ONLY"}
    )
    return {
        "expected_cells": expected,
        "actual_cells": len(actual_cells),
        "status_counts": dict(sorted(status_counts.items())),
        "missing_cells": missing,
        "failed_cell_ids": failed,
    }


def _execute_missing_segment(context: ResumeContext, segment: ResumeSegment) -> JsonObject:
    selected_ids = set(segment.strategy_ids)
    bindings = tuple(
        binding
        for binding in context.bindings
        if binding.strategy.strategy_id in selected_ids
    )
    segment_worker = ReplayBackfill(
        adapter=replay_backfill_cli.build_adapter(context.lottery_type, bindings),
        strategies=tuple(binding.strategy for binding in bindings),
        draws=context.worker.draws,
        source_identity=context.source_identity,
        store=_FixedRunStore(
            SQLiteBackfillStore(context.database),
            context.worker.manifest(context.selection),
        ),
        execution_version=context.execution_version,
        source_hash=context.source_hash,
        strategy_sources={
            strategy_id: context.worker.sources[strategy_id]
            for strategy_id in segment.strategy_ids
        },
        source_history_provenance_status=str(context.worker.source_history_provenance_status),
    )
    return segment_worker.execute(
        BackfillSelection(start_date=segment.start_date, end_date=segment.end_date)
    )


def _print_report(
    *,
    mode: str,
    contexts: Sequence[ResumeContext],
    summary: dict[str, object],
    segments: Sequence[dict[str, object]],
) -> None:
    output = {
        "mode": mode,
        "lottery_type": contexts[0].lottery_type.value if contexts else None,
        "evaluation_scopes": [
            {
                "strategy_ids": [binding.strategy.strategy_id for binding in context.bindings],
                "read_mode": DrawReadMode.EXPERIMENT.value,
                "latest": context.selection.latest,
                "period_count": len(context.targets),
                "first_draw_id": context.targets[0].draw_number,
                "first_draw_date": context.targets[0].draw_date.isoformat(),
                "last_draw_id": context.targets[-1].draw_number,
                "last_draw_date": context.targets[-1].draw_date.isoformat(),
            }
            for context in contexts
        ],
        **summary,
        "segments": list(segments),
    }
    print(json.dumps(output, ensure_ascii=False, indent=2, sort_keys=True))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", type=Path, required=True, help="interrupted replay DB")
    parser.add_argument("--source-database", type=Path, required=True, help="read-only source DB")
    parser.add_argument(
        "--lottery-type", choices=[item.value for item in LotteryType], required=True
    )
    parser.add_argument("--strategy-id", action="append", required=True)
    selection = parser.add_mutually_exclusive_group(required=True)
    selection.add_argument("--all-draws", action="store_true")
    selection.add_argument(
        "--latest",
        type=int,
        help="most recent N draws within the permitted experiment selection period",
    )
    selection.add_argument("--start-date", type=date.fromisoformat)
    parser.add_argument("--end-date", type=date.fromisoformat)
    parser.add_argument("--weighted-subset-cohort-csv", type=Path)
    parser.add_argument("--run", action="store_true", help="execute the planned missing segments")
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    test_only_external_database_root: Path | None = None,
) -> int:
    version_status = check_official_tool_version(
        "msa_backfill_resume", argv, tool_path=Path(__file__)
    )
    if version_status:
        return version_status
    parser = _parser()
    args = parser.parse_args(argv)
    try:
        if LotteryType(args.lottery_type) == LotteryType.BIG_LOTTO:
            excluded = {
                strategy_id: SCHEDULING_EXCLUSION_REASONS[strategy_id]
                for strategy_id in args.strategy_id
                if strategy_id in SCHEDULING_EXCLUSION_REASONS
            }
            if excluded:
                raise ResumeError(f"replay scheduling excluded: {excluded}")
        selection = _selection_from_args(args)
        source_database = args.source_database.expanduser()
        if not source_database.is_absolute():
            raise ResumeError("--source-database must be an absolute path")
        source_database = source_database.resolve(strict=True)
        database = replay_backfill_cli.resolve_output_database(
            args.database,
            test_only_external_database_root=test_only_external_database_root,
        )
        if source_database == database.resolve(strict=False):
            raise ResumeError("source and output database must differ")
        if not args.strategy_id:
            raise ResumeError("at least one --strategy-id is required")
        lottery_type = LotteryType(args.lottery_type)
        if args.weighted_subset_cohort_csv is not None:
            args.weighted_subset_cohort_csv = args.weighted_subset_cohort_csv.expanduser()
            if not args.weighted_subset_cohort_csv.is_absolute():
                raise ResumeError("--weighted-subset-cohort-csv must be an absolute path")
            args.weighted_subset_cohort_csv = args.weighted_subset_cohort_csv.resolve(strict=True)

        _assert_database_writer_available(database)
        contexts = _build_contexts(
            lottery_type=lottery_type,
            source_database=source_database,
            database=database,
            strategy_ids=tuple(args.strategy_id),
            selection=selection,
            weighted_subset_cohort_csv=args.weighted_subset_cohort_csv,
        )
        existing_by_context = tuple(_load_existing_cells(context) for context in contexts)
        for context, existing in zip(contexts, existing_by_context, strict=True):
            _validate_existing_run_manifests(context)
            _validate_existing_identities(context, existing)
        if replay_backfill_cli.source_database_hash(source_database) != contexts[0].source_hash:
            raise ResumeError("source data identity changed before the resume plan completed")
        if replay_backfill_cli.execution_source_identity() != contexts[0].execution_version:
            raise ResumeError("program identity changed before the resume plan completed")
        _assert_database_writer_available(database)
        segment_records, executable_segments = _segment_records(
            contexts,
            existing_by_context,
            weighted_subset_cohort_csv=args.weighted_subset_cohort_csv,
        )
        current_summary = _summary(contexts, existing_by_context)
        if not args.run or not executable_segments:
            is_complete = (
                current_summary["missing_cells"] == 0
                and not current_summary["failed_cell_ids"]
            )
            _print_report(
                mode=(
                    "PLAN"
                    if segment_records
                    else "COMPLETED"
                    if is_complete
                    else "INCOMPLETE"
                ),
                contexts=contexts,
                summary=current_summary,
                segments=segment_records,
            )
            return (
                0
                if current_summary["missing_cells"] == 0
                and not current_summary["failed_cell_ids"]
                else (2 if not segment_records else 0)
            )

        segment_error: str | None = None
        for context, segment in executable_segments:
            try:
                _assert_database_writer_available(database)
                if replay_backfill_cli.execution_source_identity() != context.execution_version:
                    raise ResumeError("program identity changed before a replay segment")
                if replay_backfill_cli.source_database_hash(source_database) != context.source_hash:
                    raise ResumeError("source data identity changed before a replay segment")
                _execute_missing_segment(context, segment)
            except Exception as exc:
                segment_error = str(exc)
                break

        final_existing = tuple(_load_existing_cells(context) for context in contexts)
        for context, existing in zip(contexts, final_existing, strict=True):
            _validate_existing_run_manifests(context)
            _validate_existing_identities(context, existing)
        final_summary = _summary(contexts, final_existing)
        is_complete = (
            final_summary["missing_cells"] == 0 and not final_summary["failed_cell_ids"]
        )
        _print_report(
            mode="COMPLETED" if is_complete else "INCOMPLETE",
            contexts=contexts,
            summary=final_summary,
            segments=segment_records,
        )
        if (
            segment_error is not None
            or final_summary["missing_cells"] != 0
            or final_summary["failed_cell_ids"]
        ):
            if segment_error is not None:
                print(f"resume stopped: {segment_error}", file=sys.stderr)
            return 2
        return 0
    except (OSError, sqlite3.Error, ResumeError, ValueError) as exc:
        print(f"msa_backfill_resume: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
