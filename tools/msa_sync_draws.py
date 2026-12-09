#!/usr/bin/env python3
"""Compare official scheduler draws with replay sources and append to lottolab.db."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast

from lottolab.domain.draws import LotteryType
from lottolab.domain.ingestion import (
    DrawCsvParseResult,
    LotteryRuleStatus,
    NormalizedDrawInput,
)
from lottolab.infrastructure.imports.csv_draws import normalized_draw_record_hash
from lottolab.infrastructure.persistence.database_registry import verify_registry
from lottolab.infrastructure.persistence.draw_schema import (
    LocalDataPaths,
    verify_schema_read_only,
)
from lottolab.infrastructure.persistence.project_database_paths import (
    project_database_directory,
    require_project_database_write_ready,
)
from lottolab.infrastructure.persistence.repositories import SQLiteDrawDataRepository

GAMES = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
SOURCE_COLUMNS = {
    "lottery_type",
    "draw_number",
    "draw_date",
    "main_numbers_json",
    "special_numbers_json",
}


@dataclass(frozen=True)
class Draw:
    date: str
    main: tuple[int, ...]
    special: tuple[int, ...]


def _decode(draw_date: str, main: str, special: str) -> Draw | None:
    raw_main: Any = json.loads(main)
    raw_special: Any = json.loads(special)
    if raw_main is None or raw_special is None:
        return None
    if not isinstance(raw_main, list) or not isinstance(raw_special, list):
        raise ValueError("draw numbers must be JSON arrays")
    main_numbers = cast(list[object], raw_main)
    special_numbers = cast(list[object], raw_special)
    if any(type(number) is not int for number in main_numbers + special_numbers):
        raise ValueError("draw numbers must be exact integers")
    return Draw(
        draw_date,
        tuple(sorted(cast(list[int], main_numbers))),
        tuple(cast(list[int], special_numbers)),
    )


def _read(path: Path, query: str) -> tuple[dict[tuple[str, str], Draw | None], int]:
    records: dict[tuple[str, str], Draw | None] = {}
    unknown = 0
    with sqlite3.connect(path.resolve(strict=True).as_uri() + "?mode=ro", uri=True) as conn:
        conn.execute("BEGIN")
        for game, number, draw_date, main, special in conn.execute(query):
            key = (game, number)
            draw = _decode(draw_date, main, special)
            if draw is None:
                unknown += 1
            if key in records:
                previous = records[key]
                if previous is not None and draw is not None and previous != draw:
                    raise ValueError(f"conflicting records in {path}: {key}: {previous} != {draw}")
                if previous is None and draw is not None:
                    records[key] = draw
            else:
                records[key] = draw
    return records, unknown


def _project_root() -> Path:
    checkout = Path(__file__).resolve().parents[1]
    common_directory = subprocess.check_output(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=checkout,
        text=True,
    ).strip()
    return Path(common_directory).resolve().parent


def compare(
    source: dict[tuple[str, str], Draw],
    target: dict[tuple[str, str], Draw | None],
    games: tuple[str, ...],
    *,
    unknown_is_conflict: bool = True,
) -> tuple[list[tuple[tuple[str, str], Draw]], list[str]]:
    missing: list[tuple[tuple[str, str], Draw]] = []
    conflicts: list[str] = []
    for key, draw in sorted(source.items()):
        if key[0] not in games:
            continue
        if key not in target:
            missing.append((key, draw))
        elif target[key] is None:
            if unknown_is_conflict:
                conflicts.append(f"{key[0]} {key[1]} exists in target but its numbers are missing")
        elif target[key] != draw:
            conflicts.append(f"{key[0]} {key[1]} official={draw} target={target[key]}")
    return missing, conflicts


def _load_official(source_path: Path) -> dict[tuple[str, str], Draw]:
    source, unknown = _read(
        source_path,
        "SELECT lottery_type,draw_number,draw_date,"
        "main_numbers_json,special_numbers_json FROM draws",
    )
    if unknown:
        raise ValueError(f"source database has {unknown} draws without numbers")
    if not source:
        raise ValueError("source database contains no complete draws")
    complete = {key: draw for key, draw in source.items() if draw is not None}
    if len(complete) != len(source):
        raise ValueError("source database has an incomplete draw identity")
    return complete


def _validate_source(source_path: Path, target: Path) -> None:
    if not source_path.is_file():
        raise ValueError(f"source database is not an existing regular file: {source_path}")
    if target.exists() and source_path.samefile(target):
        raise ValueError("source database and target database are the same file")
    with sqlite3.connect(source_path.resolve(strict=True).as_uri() + "?mode=ro", uri=True) as conn:
        table = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='draws'"
        ).fetchone()
        if table is None:
            raise ValueError("source database is missing draws table")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(draws)")}
        missing = SOURCE_COLUMNS - columns
        if missing:
            raise ValueError(
                f"source database draws table missing columns: {', '.join(sorted(missing))}"
            )


def report(source_path: Path, directory: Path) -> tuple[dict[tuple[str, str], Draw], list[str]]:
    source = _load_official(source_path)
    config = json.loads((directory / "database-locations.json").read_text())
    bindings = config["read_databases"]
    inputs = [
        (
            "draw input (new backfills)",
            directory / "lottolab.db",
            GAMES,
            "SELECT lottery_type,draw_number,draw_date,main_numbers_json,"
            "special_numbers_json FROM draws",
        ),
        (
            "backfill results (sealed)",
            directory / bindings["LOTTOLAB_REPLAY_BACKFILL_DB"],
            GAMES,
            "SELECT lottery_type,target_draw_id,target_draw_date,actual_main_numbers_json,"
            "actual_special_numbers_json FROM replay_backfill_targets",
        ),
        (
            "T539 historical results (sealed)",
            directory / bindings["LOTTOLAB_T539_HISTORICAL_DB"],
            ("DAILY_539",),
            "SELECT lottery_type,draw_id,draw_date,main_numbers_json,'[]' FROM source_draws",
        ),
        (
            "P638 replay results (sealed)",
            directory / bindings["LOTTOLAB_P638_CURRENT_REPLAY_DB"],
            ("POWER_LOTTO",),
            "SELECT 'POWER_LOTTO',draw_number,draw_date,main_numbers_json,"
            "json_array(second_number) "
            "FROM draws",
        ),
    ]
    input_conflicts: list[str] = []
    for label, path, games, query in inputs:
        target, unknown = _read(path, query)
        missing, conflicts = compare(
            source,
            target,
            games,
            unknown_is_conflict=path == directory / "lottolab.db",
        )
        print(f"SOURCE {label}: {path}")
        if unknown:
            print(f"  records without draw numbers: {unknown}")
        for game in games:
            rows = [(key, draw) for key, draw in missing if key[0] == game]
            print(f"  {game}: {len(rows)} missing")
            for (_, number), draw in rows:
                print(
                    f"    {number} {draw.date} main={list(draw.main)} special={list(draw.special)}"
                )
        for conflict in conflicts:
            print(f"CONFLICT {path}: {conflict}", file=sys.stderr)
        if path == directory / "lottolab.db":
            input_conflicts.extend(conflicts)
    return source, input_conflicts


def build_import_result(
    source: dict[tuple[str, str], Draw], game: str, missing: list[tuple[tuple[str, str], Draw]]
) -> DrawCsvParseResult:
    lottery = LotteryType(game)
    rows: list[NormalizedDrawInput] = []
    for index, ((_, number), draw) in enumerate(missing, start=1):
        draw_date = date.fromisoformat(draw.date)
        rows.append(
            NormalizedDrawInput(
                source_row_number=index,
                lottery_type=lottery,
                draw_number=number,
                draw_date=draw_date,
                main_numbers=draw.main,
                special_numbers=draw.special,
                source=f"sqlite:official-scheduler/draws/{game}/{number}",
                normalized_record_hash=normalized_draw_record_hash(
                    lottery_type=lottery,
                    draw_number=number,
                    draw_date_value=draw_date,
                    main_numbers=draw.main,
                    special_numbers=draw.special,
                ),
                rule_status=LotteryRuleStatus.PROVEN,
                source_name="official_scheduler_database",
            )
        )
    canonical_rows = [
        (game, number, draw.date, draw.main, draw.special)
        for (game, number), draw in sorted(source.items())
    ]
    content_hash = hashlib.sha256(
        json.dumps(canonical_rows, separators=(",", ":"), sort_keys=True).encode()
    ).hexdigest()
    return DrawCsvParseResult(
        source_filename="official_scheduler_database",
        content_sha256=content_hash,
        parser_version="OFFICIAL_SCHEDULER_SYNC_V1",
        total_rows=len(rows),
        blank_rows=0,
        duplicate_input_rows=0,
        conflicting_input_rows=0,
        ignored_columns=(),
        normalized_rows=tuple(rows),
        errors=(),
    )


def _verify_readback(target_path: Path, expected: dict[tuple[str, str], Draw]) -> None:
    current, _ = _read(
        target_path,
        "SELECT lottery_type,draw_number,draw_date,"
        "main_numbers_json,special_numbers_json FROM draws",
    )
    mismatches = [key for key, draw in expected.items() if current.get(key) != draw]
    if mismatches:
        raise RuntimeError(f"read-back mismatch for {mismatches}")


@contextmanager
def _write_guard(target: Path) -> Generator[None]:
    canonical_directory = project_database_directory()
    lock_directory = (
        canonical_directory / "locks"
        if target.resolve().is_relative_to(canonical_directory.resolve())
        else target.parent / "locks"
    )
    lock_directory.mkdir(parents=True, exist_ok=True)
    lock_path = lock_directory / f"{target.name}.writer.lock"
    lease_path = lock_directory / f"{target.name}.lease.json"
    with lock_path.open("a+b") as lock_file:
        try:
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise RuntimeError(f"writer lock is held: {lock_path}") from exc
        lease = {
            "task_id": f"MSA_SYNC_DRAWS_{uuid.uuid4().hex}",
            "mode": "WRITE",
            "started_at": datetime.now(UTC).isoformat(),
            "expected_end_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
            "authorization_sentence_location": "interactive terminal confirmation; typed y",
        }
        try:
            with lease_path.open("x", encoding="utf-8") as lease_file:
                json.dump(lease, lease_file)
                lease_file.flush()
                os.fsync(lease_file.fileno())
        except FileExistsError as exc:
            raise RuntimeError(f"database write lease already exists: {lease_path}") from exc
        try:
            yield
        finally:
            lease_path.unlink(missing_ok=True)
            fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)


def _backup_database(target: Path, scratch_root: Path) -> Path:
    backup_dir = scratch_root / "draw-sync-backups"
    backup_dir.mkdir(parents=True, exist_ok=True)
    backup = backup_dir / f"lottolab-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')}.sqlite3"
    shutil.copy2(target, backup)
    with backup.open("rb") as backup_file:
        os.fsync(backup_file.fileno())
    return backup


def _restore_database(target: Path, backup: Path) -> None:
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.restore")
    shutil.copy2(backup, temporary)
    with temporary.open("rb") as restore_file:
        os.fsync(restore_file.fileno())
    os.replace(temporary, target)


def confirm_interactively(prompt: str) -> bool:
    return input(prompt).strip() == "y"


def execute_sync(
    source: dict[tuple[str, str], Draw],
    target: Path,
    scratch_root: Path,
    *,
    confirm: Callable[[str], bool],
    verify: Callable[[Path, dict[tuple[str, str], Draw]], None] = _verify_readback,
    source_path: Path | None = None,
) -> tuple[int, Path | None]:
    paths = LocalDataPaths(target.parent, target)
    if not verify_schema_read_only(paths):
        raise ValueError("target is not an initialized, current draw database")
    target_draws, _ = _read(
        target,
        "SELECT lottery_type,draw_number,draw_date,"
        "main_numbers_json,special_numbers_json FROM draws",
    )
    missing, conflicts = compare(source, target_draws, GAMES)
    if conflicts:
        for conflict in conflicts:
            print(f"CONFLICT {conflict}", file=sys.stderr)
        raise ValueError("draw conflicts found; no database was written")
    if not missing:
        print("0 new draws; database is already current")
        return 0, None
    if target.resolve() == project_database_directory().resolve() / "lottolab.db":
        registry = verify_registry(project_database_directory().parent.parent)
        if registry.status != "OK":
            raise ValueError(f"database registry verification failed: {registry.status}")
        require_project_database_write_ready(target)
    with sqlite3.connect(target.as_uri() + "?mode=ro", uri=True) as connection:
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
    if journal_mode.casefold() != "delete":
        raise ValueError(f"database must use rollback journal mode, found {journal_mode}")
    backup_hint = scratch_root / "draw-sync-backups" / "lottolab-<UTC timestamp>.sqlite3"
    prompt = (
        f"Append {len(missing)} draws to {target}? Backup will be written under "
        f"{backup_hint.parent}. Type y to continue: "
    )
    if source_path is not None:
        digest = hashlib.sha256(source_path.read_bytes()).hexdigest()
        details = [f"Source: {source_path.resolve()}", f"Source SHA-256: {digest}"]
        for game in GAMES:
            numbers = sorted(key[1] for key, _ in missing if key[0] == game)
            span = f"{numbers[0]}-{numbers[-1]}" if numbers else "none"
            details.append(f"{game}: {len(numbers)} new draws; range: {span}")
        prompt = "\n".join(details) + "\n" + prompt
    if not confirm(prompt):
        print("Cancelled; no database was written")
        return 0, None
    target_before = hashlib.sha256(target.read_bytes()).hexdigest()
    with _write_guard(target):
        backup = _backup_database(target, scratch_root)
        try:
            by_game = {
                game: [(key, draw) for key, draw in missing if key[0] == game] for game in GAMES
            }
            for game, rows in by_game.items():
                if rows:
                    result = build_import_result(source, game, rows)
                    repository = SQLiteDrawDataRepository(paths)
                    repository.apply_valid_import(result)
            expected = {key: draw for key, draw in missing}
            verify(target, expected)
            return len(missing), backup
        except Exception as exc:
            _restore_database(target, backup)
            restored_hash = hashlib.sha256(target.read_bytes()).hexdigest()
            if restored_hash != target_before:
                raise RuntimeError(
                    "read-back failed and byte-for-byte database restoration failed"
                ) from exc
            raise


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--execute", action="store_true", help="append after terminal confirmation")
    parser.add_argument("--source", type=Path, help="source SQLite database (default: scheduler)")
    args = parser.parse_args()
    if args.execute and (not sys.stdin.isatty() or not sys.stdout.isatty()):
        print("ERROR: --execute requires an interactive terminal", file=sys.stderr)
        return 1
    try:
        project = _project_root()
        directory = project / "data" / "databases"
        source_path = (
            args.source or Path.home() / "Library/Application Support/LottoLab/lottolab.db"
        )
        if args.source is not None:
            _validate_source(source_path, directory / "lottolab.db")
            print(f"SOURCE database: {source_path.resolve()}")
        source, conflicts = report(source_path, directory)
        if conflicts:
            return 1
        if not args.execute:
            return 0
        target = directory / "lottolab.db"
        canonical_target = project_database_directory().resolve() / "lottolab.db"
        if directory.is_symlink() or target.is_symlink() or target.resolve() != canonical_target:
            raise ValueError("write target must be the canonical lottolab.db file")
        count, backup = execute_sync(
            source,
            target,
            project / ".task-data" / "_scratch" / "draw-sync",
            confirm=confirm_interactively,
            source_path=source_path,
        )
        if backup is not None:
            print(f"Appended {count} draws; backup: {backup}")
        return 0
    except (OSError, ValueError, RuntimeError, sqlite3.Error, KeyError) as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
