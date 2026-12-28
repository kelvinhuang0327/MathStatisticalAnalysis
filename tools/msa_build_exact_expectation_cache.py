#!/usr/bin/env python3
"""Build the read-only persistent exact expectation cache for Replay ranking."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import argparse
import json
import multiprocessing
import os
import random
import sqlite3
import sys
from collections.abc import Sequence
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from time import perf_counter
from typing import cast

from lottolab.application import replay_official_ranking as ranking
from lottolab.application.replay_official_ranking import (
    BigLottoExpectations,
    compute_geometry_expectations,
    open_exact_expectation_cache_read_only,
    portfolio_geometry_key,
    portfolio_geometry_key_json,
    representative_tickets_from_geometry_key,
)
from lottolab.infrastructure.persistence.project_database_paths import (
    canonical_project_root,
    project_database_environment,
)
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    _resolve_execution_lineage_groups,
)

PROJECT_ROOT = canonical_project_root()
EXACT_EXPECTATION_SCHEMA = ranking.EXACT_EXPECTATION_SCHEMA
_MAX_WORKERS = 4

GeometryKey = tuple[tuple[int, int], ...]
CacheKey = tuple[int, str]
CacheValue = BigLottoExpectations


@dataclass(frozen=True)
class CachePlan:
    source_databases: tuple[Path, ...]
    output_database: Path
    grid_count: int
    geometries: dict[CacheKey, GeometryKey]
    seed_rows: dict[CacheKey, CacheValue]
    output_rows: dict[CacheKey, CacheValue]
    seed_key_count: int
    output_key_count: int
    missing_keys: tuple[CacheKey, ...]
    seed_sample_count: int
    measured_rows: dict[CacheKey, CacheValue]
    seconds_per_key: float
    estimated_seconds: float
    missing_by_strategy: dict[tuple[str, str], int]

    @property
    def measured_key_count(self) -> int:
        return len(self.measured_rows)


def _open_read_only(database: Path) -> sqlite3.Connection:
    resolved = database.expanduser().resolve(strict=True)
    connection = sqlite3.connect(f"{resolved.as_uri()}?mode=ro", uri=True, timeout=30)
    connection.execute("PRAGMA query_only=ON")
    return connection


def _decode_geometry_key(value: object) -> GeometryKey:
    if not isinstance(value, str):
        raise ValueError("geometry_key must be text")
    decoded: object = json.loads(value)
    if not isinstance(decoded, list):
        raise ValueError("geometry_key must encode a list")
    parts: list[tuple[int, int]] = []
    for item in cast(list[object], decoded):
        if not isinstance(item, list):
            raise ValueError("geometry_key contains an invalid pair")
        pair = cast(list[object], item)
        if len(pair) != 2 or type(pair[0]) is not int or type(pair[1]) is not int:
            raise ValueError("geometry_key contains an invalid pair")
        parts.append((pair[0], pair[1]))
    key = tuple(parts)
    if portfolio_geometry_key_json(key) != value:
        raise ValueError("geometry_key is not in canonical compact JSON format")
    return key


def _read_cache_rows(database: Path) -> dict[CacheKey, CacheValue]:
    connection = open_exact_expectation_cache_read_only(database)
    rows: dict[CacheKey, CacheValue] = {}
    try:
        for ticket_count, geometry_text, old, current, checksum in connection.execute(
            "SELECT ticket_count,geometry_key,rule_o,current,checksum "
            "FROM exact_any_prize_expectation ORDER BY ticket_count,geometry_key"
        ):
            if type(ticket_count) is not int or ticket_count < 1:
                raise ValueError("cache ticket_count must be a positive integer")
            geometry_key = _decode_geometry_key(geometry_text)
            tickets = representative_tickets_from_geometry_key(geometry_key, ticket_count)
            if portfolio_geometry_key(tickets) != geometry_key:
                raise ValueError("cache geometry_key does not round-trip")
            rows[(ticket_count, geometry_text)] = BigLottoExpectations.from_cache(
                ticket_count, geometry_text, old, current, checksum
            )
    finally:
        connection.close()
    return rows


def _validate_positive_draw_id(value: int) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("max_draw_id must be a positive integer")
    return value


def _parse_positive_int(raw: str) -> int:
    if not raw or not raw.isascii() or not raw.isdigit():
        raise argparse.ArgumentTypeError("must be a positive integer")
    value = int(raw)
    if value < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return value


def _validate_workers(workers: int) -> int:
    if type(workers) is not int or not 1 <= workers <= _MAX_WORKERS:
        raise ValueError(f"workers must be an integer between 1 and {_MAX_WORKERS}")
    return workers


def _parse_workers(raw: str) -> int:
    if not raw or not raw.isascii() or not raw.isdigit():
        raise argparse.ArgumentTypeError(f"must be an integer between 1 and {_MAX_WORKERS}")
    value = int(raw)
    if not 1 <= value <= _MAX_WORKERS:
        raise argparse.ArgumentTypeError(f"must be an integer between 1 and {_MAX_WORKERS}")
    return value


def _paths_match(candidate_resolved: Path, registered: Path) -> bool:
    registered_expanded = registered.expanduser()
    if candidate_resolved == registered_expanded.resolve(strict=False):
        return True
    try:
        return candidate_resolved.samefile(registered_expanded)
    except OSError:
        return False


def _validate_source_path(
    database: Path,
    *,
    project_root: Path,
    registered_databases: Sequence[Path] = (),
) -> Path:
    expanded = database.expanduser()
    if expanded.is_absolute():
        current = Path(expanded.anchor)
        parts = expanded.parts[1:]
    else:
        current = Path.cwd().resolve(strict=False)
        parts = expanded.parts
    for part in parts:
        current /= part
        if current.is_symlink():
            raise ValueError("--db path must not contain symlinks")
    candidate_resolved = expanded.resolve(strict=False)
    data_root = (project_root.expanduser() / "data").resolve(strict=False)
    if candidate_resolved.is_relative_to(data_root):
        raise ValueError("--db is forbidden inside the project's data/ directory")
    for registered in registered_databases:
        if _paths_match(candidate_resolved, registered):
            raise ValueError("--db must not be a registered project database")
    resolved = expanded.resolve(strict=True)
    if not resolved.is_file():
        raise ValueError("--db must be a file path")
    return resolved


def _active_execution_triples(
    connection: sqlite3.Connection,
) -> set[tuple[str, str, str]] | None:
    has_lineage = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' "
        "AND name='replay_backfill_execution_lineage'"
    ).fetchone()
    if has_lineage is None:
        return None
    resolutions = _resolve_execution_lineage_groups(connection, "BIG_LOTTO")
    return {
        (
            resolution.cohort_key[1],
            resolution.cohort_key[2],
            resolution.effective_execution_version,
        )
        for resolution in resolutions
        if resolution.lineage_status == "RESOLVED"
        and resolution.effective_execution_version is not None
    }


def _collect_source_geometries(
    database: Path,
    *,
    max_draw_id: int | None = None,
    active_only: bool = False,
    selected_strategies: Sequence[str] = (),
) -> tuple[int, dict[CacheKey, GeometryKey], dict[str, set[CacheKey]]]:
    checked_max_draw_id = None if max_draw_id is None else _validate_positive_draw_id(max_draw_id)
    selected_set = set(selected_strategies) if selected_strategies else None
    connection = _open_read_only(database)
    geometries: dict[CacheKey, GeometryKey] = {}
    strategy_keys: dict[str, set[CacheKey]] = {}
    grid_count = 0
    current_identity: str | None = None
    current_strategy = ""
    saved_tickets: list[tuple[int, ...]] = []

    def save_current() -> None:
        nonlocal grid_count, saved_tickets
        if current_identity is None:
            return
        if not saved_tickets:
            raise ValueError(f"complete Big Lotto cell {current_identity} has no tickets")
        key = portfolio_geometry_key(tuple(saved_tickets))
        ticket_count = len(saved_tickets)
        geometry_text = portfolio_geometry_key_json(key)
        cache_key = (ticket_count, geometry_text)
        geometries[cache_key] = key
        strategy_keys.setdefault(current_strategy, set()).add(cache_key)
        grid_count += 1
        saved_tickets = []

    def consume_ticket_row(
        cell_identity: object,
        strategy_label: str,
        ticket_position: object,
        main_numbers_json: object,
    ) -> None:
        nonlocal current_identity, current_strategy
        if not isinstance(cell_identity, str) or type(ticket_position) is not int:
            raise ValueError("replay database contains an invalid saved ticket row")
        if current_identity != cell_identity:
            save_current()
            current_identity = cell_identity
            current_strategy = strategy_label
        if ticket_position != len(saved_tickets) + 1:
            raise ValueError(f"complete Big Lotto cell {cell_identity} has unordered tickets")
        if not isinstance(main_numbers_json, str):
            raise ValueError(f"complete Big Lotto cell {cell_identity} has invalid ticket JSON")
        decoded: object = json.loads(main_numbers_json)
        if not isinstance(decoded, list):
            raise ValueError(f"complete Big Lotto cell {cell_identity} has invalid ticket JSON")
        numbers = cast(list[object], decoded)
        if any(type(number) is not int for number in numbers):
            raise ValueError(f"complete Big Lotto cell {cell_identity} has invalid ticket JSON")
        saved_tickets.append(tuple(cast(int, number) for number in numbers))

    try:
        if checked_max_draw_id is not None:
            for (target_draw_id,) in connection.execute(
                "SELECT DISTINCT target_draw_id "
                "FROM replay_backfill_cells "
                "WHERE lottery_type='BIG_LOTTO' AND execution_status='COMPLETE'"
            ):
                if (
                    not isinstance(target_draw_id, str)
                    or not target_draw_id
                    or not target_draw_id.isascii()
                    or not target_draw_id.isdigit()
                    or int(target_draw_id) < 1
                ):
                    raise ValueError(
                        f"complete Big Lotto cell has invalid target_draw_id: {target_draw_id!r}"
                    )
        active_triples = _active_execution_triples(connection) if active_only else None
        if active_triples is not None or selected_set is not None:
            if checked_max_draw_id is not None:
                cell_cursor = connection.execute(
                    "SELECT cell_identity,strategy_id,strategy_version,execution_version "
                    "FROM replay_backfill_cells "
                    "WHERE lottery_type='BIG_LOTTO' AND execution_status='COMPLETE' "
                    "AND CAST(target_draw_id AS INTEGER) <= ?",
                    (checked_max_draw_id,),
                )
            else:
                cell_cursor = connection.execute(
                    "SELECT cell_identity,strategy_id,strategy_version,execution_version "
                    "FROM replay_backfill_cells "
                    "WHERE lottery_type='BIG_LOTTO' AND execution_status='COMPLETE'"
                )
            matched_cells: dict[str, str] = {}
            for cell_identity, strategy_id, strategy_version, execution_version in cell_cursor:
                if (
                    not isinstance(cell_identity, str)
                    or not isinstance(strategy_id, str)
                    or not strategy_id
                    or not isinstance(strategy_version, str)
                    or not strategy_version
                ):
                    raise ValueError(
                        f"complete Big Lotto cell {cell_identity} has invalid strategy identity"
                    )
                if active_triples is not None and (
                    not isinstance(execution_version, str)
                    or (strategy_id, strategy_version, execution_version) not in active_triples
                ):
                    continue
                strategy_label = f"{strategy_id}@{strategy_version}"
                if selected_set is not None and strategy_label not in selected_set:
                    continue
                matched_cells[cell_identity] = strategy_label
            ordered_ids = sorted(matched_cells)
            chunk_size = 500
            for start in range(0, len(ordered_ids), chunk_size):
                chunk = ordered_ids[start : start + chunk_size]
                placeholders = ",".join("?" for _ in chunk)
                for cell_identity, ticket_position, main_numbers_json in connection.execute(
                    "SELECT cell_identity,ticket_position,main_numbers_json "
                    "FROM replay_backfill_tickets "
                    f"WHERE cell_identity IN ({placeholders}) "
                    "ORDER BY cell_identity,ticket_position",
                    chunk,
                ):
                    consume_ticket_row(
                        cell_identity,
                        matched_cells[cell_identity],
                        ticket_position,
                        main_numbers_json,
                    )
            save_current()
        else:
            cell_columns = {
                str(row[1])
                for row in connection.execute("PRAGMA table_info(replay_backfill_cells)")
            }
            has_strategy_cols = {"strategy_id", "strategy_version"} <= cell_columns
            if has_strategy_cols:
                select_prefix = (
                    "SELECT c.cell_identity,c.strategy_id,c.strategy_version,"
                    "t.ticket_position,t.main_numbers_json "
                )
            else:
                select_prefix = (
                    "SELECT c.cell_identity,'<unknown>','<unknown>',"
                    "t.ticket_position,t.main_numbers_json "
                )
            if checked_max_draw_id is not None:
                cursor = connection.execute(
                    select_prefix
                    + "FROM replay_backfill_cells AS c "
                    "JOIN replay_backfill_tickets AS t ON t.cell_identity=c.cell_identity "
                    "WHERE c.lottery_type='BIG_LOTTO' AND c.execution_status='COMPLETE' "
                    "AND CAST(c.target_draw_id AS INTEGER) <= ? "
                    "ORDER BY c.cell_identity,t.ticket_position",
                    (checked_max_draw_id,),
                )
            else:
                cursor = connection.execute(
                    select_prefix
                    + "FROM replay_backfill_cells AS c "
                    "JOIN replay_backfill_tickets AS t ON t.cell_identity=c.cell_identity "
                    "WHERE c.lottery_type='BIG_LOTTO' AND c.execution_status='COMPLETE' "
                    "ORDER BY c.cell_identity,t.ticket_position"
                )
            for (
                cell_identity,
                strategy_id,
                strategy_version,
                ticket_position,
                main_numbers_json,
            ) in cursor:
                if (
                    not isinstance(strategy_id, str)
                    or not strategy_id
                    or not isinstance(strategy_version, str)
                    or not strategy_version
                ):
                    raise ValueError(
                        f"complete Big Lotto cell {cell_identity} has invalid strategy identity"
                    )
                consume_ticket_row(
                    cell_identity,
                    f"{strategy_id}@{strategy_version}",
                    ticket_position,
                    main_numbers_json,
                )
            save_current()
    finally:
        connection.close()
    return grid_count, geometries, strategy_keys


def _validate_output_path(
    output: Path,
    *,
    project_root: Path,
    input_paths: Sequence[Path],
) -> Path:
    if not output.is_absolute():
        raise ValueError("--output must be an absolute path")
    if output.is_symlink():
        raise ValueError("--output must not be a symlink")
    resolved = output.resolve(strict=False)
    data_root = (project_root / "data").resolve(strict=False)
    if resolved.is_relative_to(data_root):
        raise ValueError("--output is forbidden inside the project's data/ directory")
    scratch_root = (project_root / ".task-data" / "_scratch").resolve(strict=False)
    if resolved == scratch_root or not resolved.is_relative_to(scratch_root):
        raise ValueError("--output must be inside .task-data/_scratch")
    if "b649" in str(resolved).casefold() or any(
        part.casefold() == "lotterynew" for part in resolved.parts
    ):
        raise ValueError("--output contains a protected scratch path component")
    current = Path(output.anchor)
    for part in output.parts[1:]:
        current /= part
        if current.is_symlink():
            raise ValueError("--output path must not contain symlinks")
    if output.exists() and not output.is_file():
        raise ValueError("--output must be a file path")
    if any(resolved == path.resolve(strict=False) for path in input_paths):
        raise ValueError("--output must not replace an input database")
    return resolved


def _verify_sample(rows: dict[CacheKey, CacheValue], label: str) -> int:
    """Verify both eras without consulting process memory or the configured SQLite cache."""
    sample_size = min(len(rows), max(20, (len(rows) + 99) // 100))
    samples = random.Random(0).sample(list(rows.items()), sample_size)
    for (ticket_count, geometry_text), stored in samples:
        key = _decode_geometry_key(geometry_text)
        if compute_geometry_expectations(key, ticket_count) != stored:
            raise ValueError(
                f"{label} cache verification failed for "
                f"ticket_count={ticket_count}, geometry_key={geometry_text}"
            )
    return sample_size


def _measure_missing_keys(
    geometries: dict[CacheKey, GeometryKey], missing_keys: tuple[CacheKey, ...]
) -> tuple[dict[CacheKey, CacheValue], float, float]:
    if not missing_keys:
        return {}, 0.0, 0.0
    sample = random.Random(1).sample(missing_keys, min(20, len(missing_keys)))
    started = perf_counter()
    measured = {key: compute_geometry_expectations(geometries[key], key[0]) for key in sample}
    seconds_per_key = (perf_counter() - started) / len(sample)
    return measured, seconds_per_key, seconds_per_key * (len(missing_keys) - len(sample))


def prepare_plan(
    database: Path | Sequence[Path],
    output: Path,
    *,
    seed_cache: Path | None = None,
    project_root: Path = PROJECT_ROOT,
    max_draw_id: int | None = None,
    registered_databases: Sequence[Path] = (),
    active_only: bool = False,
    selected_strategies: Sequence[str] = (),
) -> CachePlan:
    raw_sources = (database,) if isinstance(database, Path) else tuple(database)
    if not raw_sources:
        raise ValueError("at least one source database is required")
    sources = tuple(
        _validate_source_path(
            path,
            project_root=project_root,
            registered_databases=registered_databases,
        )
        for path in raw_sources
    )
    if len(set(sources)) != len(sources):
        raise ValueError("source databases must be unique")
    inputs = list(sources)
    seed = seed_cache.expanduser().resolve(strict=True) if seed_cache is not None else None
    if seed is not None:
        inputs.append(seed)
    selected_output = _validate_output_path(output, project_root=project_root, input_paths=inputs)
    grid_count = 0
    geometries: dict[CacheKey, GeometryKey] = {}
    strategy_keys_by_source: dict[tuple[str, str], set[CacheKey]] = {}
    for source in sources:
        source_count, source_geometries, source_strategy_keys = _collect_source_geometries(
            source,
            max_draw_id=max_draw_id,
            active_only=active_only,
            selected_strategies=selected_strategies,
        )
        grid_count += source_count
        geometries.update(source_geometries)
        for strategy, keys in source_strategy_keys.items():
            strategy_keys_by_source[(str(source), strategy)] = keys
    seed_rows = {} if seed is None else _read_cache_rows(seed)
    output_rows = _read_existing_output_rows(selected_output)
    seed_sample_count = _verify_sample(seed_rows, "seed")
    _verify_sample(output_rows, "output")
    for key in seed_rows.keys() & output_rows.keys():
        if seed_rows[key] != output_rows[key]:
            raise ValueError("seed and output caches disagree")
    source_keys = set(geometries)
    seed_key_count = len(source_keys.intersection(seed_rows))
    output_key_count = len(source_keys.intersection(output_rows))
    missing = tuple(sorted(source_keys - seed_rows.keys() - output_rows.keys()))
    measured_rows, seconds_per_key, estimated = _measure_missing_keys(geometries, missing)
    missing_by_strategy = {
        identity: len(keys - seed_rows.keys() - output_rows.keys())
        for identity, keys in strategy_keys_by_source.items()
    }
    return CachePlan(
        source_databases=sources,
        output_database=selected_output,
        grid_count=grid_count,
        geometries=geometries,
        seed_rows=seed_rows,
        output_rows=output_rows,
        seed_key_count=seed_key_count,
        output_key_count=output_key_count,
        missing_keys=missing,
        seed_sample_count=seed_sample_count,
        measured_rows=measured_rows,
        seconds_per_key=seconds_per_key,
        estimated_seconds=estimated,
        missing_by_strategy=missing_by_strategy,
    )


def _read_existing_output_rows(database: Path) -> dict[CacheKey, CacheValue]:
    if not database.exists() or database.stat().st_size == 0:
        return {}
    return _read_cache_rows(database)


def _open_output_database(database: Path) -> sqlite3.Connection:
    database.parent.mkdir(parents=True, exist_ok=True)
    if database.exists():
        connection = sqlite3.connect(f"{database.as_uri()}?mode=rw", uri=True, timeout=30)
    else:
        connection = sqlite3.connect(database, timeout=30)
    table = connection.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='exact_any_prize_expectation'"
    ).fetchone()
    if table is None:
        other_tables = connection.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' LIMIT 1"
        ).fetchone()
        if other_tables is not None:
            connection.close()
            raise ValueError("existing output database has no exact_any_prize_expectation table")
        connection.execute(EXACT_EXPECTATION_SCHEMA)
        connection.commit()
    try:
        ranking.validate_exact_expectation_cache(connection, query_only=False)
    except (sqlite3.Error, TypeError, ValueError, ZeroDivisionError):
        connection.close()
        raise
    return connection


def _copy_seed_database(seed: Path, output: Path) -> None:
    """Copy every seed table into a new scratch output using SQLite's backup API."""
    output.parent.mkdir(parents=True, exist_ok=True)
    if output.exists() and output.stat().st_size:
        return
    source = _open_read_only(seed)
    destination = sqlite3.connect(output, timeout=30)
    try:
        source.backup(destination)
    finally:
        destination.close()
        source.close()


def _compute_worker_item(
    item: tuple[int, str, GeometryKey],
) -> tuple[int, str, CacheValue]:
    ticket_count, geometry_text, geometry_key = item
    return (
        ticket_count,
        geometry_text,
        compute_geometry_expectations(geometry_key, ticket_count),
    )


def _insert_cache_row(
    connection: sqlite3.Connection,
    ticket_count: int,
    geometry_text: str,
    pair: CacheValue,
) -> None:
    connection.execute(
        "INSERT INTO exact_any_prize_expectation "
        "(ticket_count,geometry_key,rule_o,current,checksum) VALUES (?,?,?,?,?)",
        (ticket_count, geometry_text, *pair.cache_values(ticket_count, geometry_text)),
    )


def execute_plan(plan: CachePlan, *, workers: int = 1) -> int:
    worker_count = _validate_workers(workers)
    connection = _open_output_database(plan.output_database)
    pending = 0
    written = 0
    try:
        output_keys = set(plan.output_rows)
        remaining: list[tuple[int, str, GeometryKey]] = []
        for ticket_count, geometry_text in sorted(plan.geometries.keys()):
            cache_key = (ticket_count, geometry_text)
            if cache_key in output_keys:
                continue
            pair = plan.seed_rows.get(cache_key) or plan.measured_rows.get(cache_key)
            if pair is None:
                if worker_count == 1:
                    pair = compute_geometry_expectations(plan.geometries[cache_key], ticket_count)
                else:
                    remaining.append((ticket_count, geometry_text, plan.geometries[cache_key]))
                    continue
            _insert_cache_row(connection, ticket_count, geometry_text, pair)
            output_keys.add(cache_key)
            pending += 1
            written += 1
            if pending >= 100:
                connection.commit()
                pending = 0
            if written % 500 == 0:
                print(f"已寫入鍵數: {written}", flush=True)
        if pending > 0:
            connection.commit()
            pending = 0
        if remaining:
            mp_context = multiprocessing.get_context("spawn")
            with ProcessPoolExecutor(
                max_workers=worker_count, mp_context=mp_context
            ) as executor:
                for ticket_count, geometry_text, pair in executor.map(
                    _compute_worker_item, remaining
                ):
                    _insert_cache_row(connection, ticket_count, geometry_text, pair)
                    output_keys.add((ticket_count, geometry_text))
                    pending += 1
                    written += 1
                    if pending >= 100:
                        connection.commit()
                        pending = 0
                    if written % 500 == 0:
                        print(f"已寫入鍵數: {written}", flush=True)
        if pending > 0:
            connection.commit()
    finally:
        connection.close()
    return written


def _print_plan(plan: CachePlan) -> None:
    for source in plan.source_databases:
        print(f"來源: {source}")
    print(f"格數: {plan.grid_count}")
    print(f"不同鍵數: {len(plan.geometries)}")
    print(f"種子快取已有鍵數: {plan.seed_key_count}")
    print(f"輸出快取已有鍵數: {plan.output_key_count}")
    print(f"尚需計算鍵數: {len(plan.missing_keys) - plan.measured_key_count}")
    print(f"實測鍵數: {plan.measured_key_count}")
    print(f"每鍵估計秒數: {plan.seconds_per_key:.6f}")
    print(f"剩餘估計秒數: {plan.estimated_seconds:.1f}")
    for (source, strategy), count in sorted(plan.missing_by_strategy.items()):
        minutes = count * plan.seconds_per_key / 60
        print(f"缺口 {source} {strategy}: {count} 組, 估計 {minutes:.2f} 分鐘")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--db", type=Path, action="append", required=True,
        help="source Replay backfill database (repeatable, read-only)",
    )
    parser.add_argument(
        "--max-draw-id",
        type=_parse_positive_int,
        required=True,
        help="selection-period positive integer draw ID upper bound",
    )
    parser.add_argument(
        "--seed-cache", type=Path, help="existing exact expectation cache (read-only)"
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="cache output under .task-data/_scratch"
    )
    parser.add_argument(
        "--workers",
        type=_parse_workers,
        default=1,
        help=f"worker processes for exact computation (1-{_MAX_WORKERS}, default: 1)",
    )
    parser.add_argument("--execute", action="store_true", help="write or resume the output cache")
    parser.add_argument(
        "--active-only",
        action="store_true",
        help="include only active Big Lotto inventory versions",
    )
    parser.add_argument(
        "--list-missing",
        action="store_true",
        help="list missing keys and estimates without writing",
    )
    parser.add_argument(
        "--copy-seed-cache",
        action="store_true",
        help="copy all seed database tables into a new output before adding missing rows",
    )
    parser.add_argument(
        "--strategy",
        action="append",
        default=[],
        help="include only this strategy_id@strategy_version (repeatable)",
    )
    args = parser.parse_args(argv)

    try:
        environment = project_database_environment(os.environ)
        registered_databases = tuple(
            Path(value)
            for key, value in environment.items()
            if key.startswith("LOTTOLAB_") and key.endswith("_DB") and value
        )
        plan = prepare_plan(
            args.db,
            args.output,
            seed_cache=args.seed_cache,
            project_root=PROJECT_ROOT,
            max_draw_id=args.max_draw_id,
            registered_databases=registered_databases,
            active_only=args.active_only,
            selected_strategies=args.strategy,
        )
        _print_plan(plan)
        if args.list_missing or not args.execute:
            print("模式: 預覽 (未建立或修改輸出檔)")
            return 0
        if args.copy_seed_cache:
            if args.seed_cache is None:
                raise ValueError("--copy-seed-cache requires --seed-cache")
            _copy_seed_database(args.seed_cache, plan.output_database)
            plan = prepare_plan(
                args.db,
                args.output,
                seed_cache=args.seed_cache,
                project_root=PROJECT_ROOT,
                max_draw_id=args.max_draw_id,
                registered_databases=registered_databases,
                active_only=args.active_only,
                selected_strategies=args.strategy,
            )
        written = execute_plan(plan, workers=args.workers)
        print(f"本次新增鍵數: {written}")
        return 0
    except (OSError, sqlite3.Error, TypeError, ValueError, ZeroDivisionError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
