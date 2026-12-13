#!/usr/bin/env python3
"""Build the read-only persistent exact expectation cache for Replay ranking."""

# pyright: reportPrivateUsage=false

from __future__ import annotations

import argparse
import json
import os
import random
import sqlite3
import sys
from collections.abc import Sequence
from dataclasses import dataclass
from fractions import Fraction
from pathlib import Path
from time import perf_counter
from typing import cast

from lottolab.application import replay_official_ranking as ranking
from lottolab.application.replay_official_ranking import (
    EXACT_EXPECTATION_CACHE_DB_ENV,
    _geometry_probability,
    open_exact_expectation_cache_read_only,
    portfolio_geometry_key,
    portfolio_geometry_key_json,
    representative_tickets_from_geometry_key,
)
from lottolab.infrastructure.persistence.project_database_paths import (
    canonical_project_root,
    project_database_environment,
)

REPLAY_BACKFILL_DB_ENV = "LOTTOLAB_REPLAY_BACKFILL_DB"
PROJECT_ROOT = canonical_project_root()
EXACT_EXPECTATION_SCHEMA = """
CREATE TABLE exact_any_prize_expectation (
    ticket_count INTEGER NOT NULL,
    geometry_key TEXT NOT NULL,
    numerator TEXT NOT NULL,
    denominator TEXT NOT NULL,
    PRIMARY KEY(ticket_count,geometry_key)
) WITHOUT ROWID
"""

GeometryKey = tuple[tuple[int, int], ...]
CacheKey = tuple[int, str]
CacheValue = tuple[str, str]


@dataclass(frozen=True)
class CachePlan:
    source_database: Path
    output_database: Path
    grid_count: int
    geometries: dict[CacheKey, GeometryKey]
    seed_rows: dict[CacheKey, CacheValue]
    output_rows: dict[CacheKey, CacheValue]
    seed_key_count: int
    output_key_count: int
    missing_keys: tuple[CacheKey, ...]
    seed_sample_count: int
    measured_key_count: int
    seconds_per_key: float
    estimated_seconds: float


def _open_read_only(database: Path) -> sqlite3.Connection:
    resolved = database.expanduser().resolve(strict=True)
    connection = sqlite3.connect(
        f"{resolved.as_uri()}?mode=ro", uri=True, timeout=30
    )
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
        for ticket_count, geometry_text, numerator, denominator in connection.execute(
            "SELECT ticket_count,geometry_key,numerator,denominator "
            "FROM exact_any_prize_expectation ORDER BY ticket_count,geometry_key"
        ):
            if type(ticket_count) is not int or ticket_count < 1:
                raise ValueError("cache ticket_count must be a positive integer")
            geometry_key = _decode_geometry_key(geometry_text)
            tickets = representative_tickets_from_geometry_key(geometry_key, ticket_count)
            if portfolio_geometry_key(tickets) != geometry_key:
                raise ValueError("cache geometry_key does not round-trip")
            if not isinstance(numerator, str) or not isinstance(denominator, str):
                raise ValueError("cache numerator and denominator must be text")
            probability = Fraction(int(numerator), int(denominator))
            if not 0 <= probability <= 1:
                raise ValueError("cached probability is outside [0, 1]")
            rows[(ticket_count, geometry_text)] = (numerator, denominator)
    finally:
        connection.close()
    return rows


def _collect_source_geometries(database: Path) -> tuple[int, dict[CacheKey, GeometryKey]]:
    connection = _open_read_only(database)
    geometries: dict[CacheKey, GeometryKey] = {}
    grid_count = 0
    current_identity: str | None = None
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
        geometries[(ticket_count, geometry_text)] = key
        grid_count += 1
        saved_tickets = []

    try:
        cursor = connection.execute(
            "SELECT c.cell_identity,t.ticket_position,t.main_numbers_json "
            "FROM replay_backfill_cells AS c "
            "JOIN replay_backfill_tickets AS t ON t.cell_identity=c.cell_identity "
            "WHERE c.lottery_type='BIG_LOTTO' AND c.execution_status='COMPLETE' "
            "ORDER BY c.cell_identity,t.ticket_position"
        )
        for cell_identity, ticket_position, main_numbers_json in cursor:
            if not isinstance(cell_identity, str) or type(ticket_position) is not int:
                raise ValueError("replay database contains an invalid saved ticket row")
            if current_identity != cell_identity:
                save_current()
                current_identity = cell_identity
            if ticket_position != len(saved_tickets) + 1:
                raise ValueError(f"complete Big Lotto cell {cell_identity} has unordered tickets")
            decoded: object = json.loads(main_numbers_json)
            if not isinstance(decoded, list):
                raise ValueError(f"complete Big Lotto cell {cell_identity} has invalid ticket JSON")
            numbers = cast(list[object], decoded)
            if any(type(number) is not int for number in numbers):
                raise ValueError(f"complete Big Lotto cell {cell_identity} has invalid ticket JSON")
            saved_tickets.append(tuple(cast(int, number) for number in numbers))
        save_current()
    finally:
        connection.close()
    return grid_count, geometries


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


def _exact_probability_without_persistent_cache(
    key: GeometryKey, ticket_count: int
) -> Fraction:
    return _geometry_probability(key, ticket_count)


def _verify_seed_sample(seed_rows: dict[CacheKey, CacheValue]) -> int:
    if not seed_rows:
        return 0
    sample_size = min(len(seed_rows), max(20, (len(seed_rows) + 99) // 100))
    samples = random.Random(0).sample(list(seed_rows.items()), sample_size)
    previous_environment = os.environ.pop(EXACT_EXPECTATION_CACHE_DB_ENV, None)
    ranking.configure_exact_expectation_cache(None)
    ranking._geometry_probability.cache_clear()
    try:
        for (ticket_count, geometry_text), (numerator, denominator) in samples:
            key = _decode_geometry_key(geometry_text)
            stored = Fraction(int(numerator), int(denominator))
            calculated = _exact_probability_without_persistent_cache(key, ticket_count)
            if calculated != stored:
                raise ValueError(
                    "seed cache verification failed for "
                    f"ticket_count={ticket_count}, geometry_key={geometry_text}"
                )
    finally:
        if previous_environment is not None:
            os.environ[EXACT_EXPECTATION_CACHE_DB_ENV] = previous_environment
            ranking.configure_exact_expectation_cache(previous_environment)
        ranking._geometry_probability.cache_clear()
    return sample_size


def _measure_missing_keys(
    geometries: dict[CacheKey, GeometryKey], missing_keys: tuple[CacheKey, ...]
) -> tuple[int, float, float]:
    candidates = missing_keys if missing_keys else tuple(sorted(geometries))
    if not candidates:
        return 0, 0.0, 0.0
    sample_size = min(20, len(candidates))
    sample = random.Random(1).sample(list(candidates), sample_size)
    previous_environment = os.environ.pop(EXACT_EXPECTATION_CACHE_DB_ENV, None)
    ranking.configure_exact_expectation_cache(None)
    ranking._geometry_probability.cache_clear()
    started = perf_counter()
    try:
        for ticket_count, geometry_text in sample:
            _exact_probability_without_persistent_cache(
                geometries[(ticket_count, geometry_text)], ticket_count
            )
        elapsed = perf_counter() - started
    finally:
        if previous_environment is not None:
            os.environ[EXACT_EXPECTATION_CACHE_DB_ENV] = previous_environment
            ranking.configure_exact_expectation_cache(previous_environment)
        ranking._geometry_probability.cache_clear()
    seconds_per_key = elapsed / sample_size
    return sample_size, seconds_per_key, seconds_per_key * len(missing_keys)


def prepare_plan(
    database: Path,
    output: Path,
    *,
    seed_cache: Path | None = None,
    project_root: Path = PROJECT_ROOT,
) -> CachePlan:
    source = database.expanduser().resolve(strict=True)
    inputs = [source]
    seed = seed_cache.expanduser().resolve(strict=True) if seed_cache is not None else None
    if seed is not None:
        inputs.append(seed)
    selected_output = _validate_output_path(
        output, project_root=project_root, input_paths=inputs
    )
    grid_count, geometries = _collect_source_geometries(source)
    seed_rows = {} if seed is None else _read_cache_rows(seed)
    seed_sample_count = _verify_seed_sample(seed_rows)
    output_rows = _read_existing_output_rows(selected_output)
    source_keys = set(geometries)
    seed_key_count = len(source_keys.intersection(seed_rows))
    output_key_count = len(source_keys.intersection(output_rows))
    missing = tuple(sorted(source_keys - seed_rows.keys() - output_rows.keys()))
    measured_count, seconds_per_key, estimated = _measure_missing_keys(geometries, missing)
    return CachePlan(
        source_database=source,
        output_database=selected_output,
        grid_count=grid_count,
        geometries=geometries,
        seed_rows=seed_rows,
        output_rows=output_rows,
        seed_key_count=seed_key_count,
        output_key_count=output_key_count,
        missing_keys=missing,
        seed_sample_count=seed_sample_count,
        measured_key_count=measured_count,
        seconds_per_key=seconds_per_key,
        estimated_seconds=estimated,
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


def execute_plan(plan: CachePlan) -> int:
    connection = _open_output_database(plan.output_database)
    pending = 0
    written = 0
    try:
        output_keys = set(plan.output_rows)
        for ticket_count, geometry_text in sorted(plan.geometries.keys()):
            cache_key = (ticket_count, geometry_text)
            if cache_key in output_keys:
                continue
            seed_value = plan.seed_rows.get(cache_key)
            if seed_value is None:
                probability = _exact_probability_without_persistent_cache(
                    plan.geometries[cache_key], ticket_count
                )
                if not 0 <= probability <= 1:
                    raise ValueError("calculated probability is outside [0, 1]")
                numerator, denominator = str(probability.numerator), str(probability.denominator)
            else:
                numerator, denominator = seed_value
            connection.execute(
                "INSERT INTO exact_any_prize_expectation "
                "(ticket_count,geometry_key,numerator,denominator) VALUES (?,?,?,?)",
                (ticket_count, geometry_text, numerator, denominator),
            )
            output_keys.add(cache_key)
            pending += 1
            written += 1
            if pending >= 100:
                connection.commit()
                pending = 0
        connection.commit()
    finally:
        connection.close()
    return written


def _print_plan(plan: CachePlan) -> None:
    print(f"格數: {plan.grid_count}")
    print(f"不同鍵數: {len(plan.geometries)}")
    print(f"種子快取已有鍵數: {plan.seed_key_count}")
    print(f"輸出快取已有鍵數: {plan.output_key_count}")
    print(f"尚需計算鍵數: {len(plan.missing_keys)}")
    print(f"實測鍵數: {plan.measured_key_count}")
    print(f"每鍵估計秒數: {plan.seconds_per_key:.6f}")
    print(f"剩餘估計秒數: {plan.estimated_seconds:.1f}")


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", type=Path, help="source Replay backfill database (read-only)")
    parser.add_argument(
        "--seed-cache", type=Path, help="existing exact expectation cache (read-only)"
    )
    parser.add_argument(
        "--output", type=Path, required=True, help="cache output under .task-data/_scratch"
    )
    parser.add_argument("--execute", action="store_true", help="write or resume the output cache")
    args = parser.parse_args(argv)

    try:
        environment = project_database_environment(os.environ)
        configured_database = args.db or (
            Path(environment[REPLAY_BACKFILL_DB_ENV])
            if environment.get(REPLAY_BACKFILL_DB_ENV)
            else None
        )
        if configured_database is None:
            raise ValueError("--db is required when LOTTOLAB_REPLAY_BACKFILL_DB is not registered")
        plan = prepare_plan(
            configured_database,
            args.output,
            seed_cache=args.seed_cache,
        )
        _print_plan(plan)
        if not args.execute:
            print("模式: 預覽 (未建立或修改輸出檔)")
            return 0
        written = execute_plan(plan)
        print(f"本次新增鍵數: {written}")
        return 0
    except (OSError, sqlite3.Error, TypeError, ValueError, ZeroDivisionError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
