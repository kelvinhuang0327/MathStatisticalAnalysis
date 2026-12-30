#!/usr/bin/env python3
"""Compare official scheduler draws with replay sources and append to lottolab.db."""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import shlex
import sqlite3
import ssl
import subprocess
import sys
import uuid
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, cast
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from zoneinfo import ZoneInfo

from lottolab.application.draw_automation import DrawProviderUnavailableError
from lottolab.domain.draws import LotteryType
from lottolab.domain.ingestion import (
    DrawCsvParseResult,
    LotteryRuleStatus,
    NormalizedDrawInput,
)
from lottolab.infrastructure.imports.csv_draws import normalized_draw_record_hash
from lottolab.infrastructure.official_draw_increment import StoredDraw, fetch_increment
from lottolab.infrastructure.official_draw_sync import (
    OFFICIAL_RESULTS_URL,
    RULES,
    OfficialDraw,
    parse_official_result_page,
    provider_draw_to_official,
    validate_increment,
)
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
from lottolab.infrastructure.taiwan_lottery_draw_provider import (
    MAX_RESPONSE_BYTES,
    DrawProviderTLSVerificationError,
    TaiwanLotteryDrawProvider,
)

try:
    from .msa_main_freshness import check_official_tool_version
except ImportError:
    from msa_main_freshness import check_official_tool_version

GAMES = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
SCHEDULER_SOURCE_NAME = "official_scheduler_database"
OFFICIAL_API_SOURCE_NAME = "TAIWAN_LOTTERY_OFFICIAL_API"
PROJECT_DATABASE_SOURCE_NAME = "project_canonical_database"
OFFICIAL_STAGE_FILENAME = "taiwan_lottery_official_api"
OFFICIAL_PAGE_MAX_BYTES = 1_000_000
UNREACHABLE_MARKER = "OFFICIAL_UNREACHABLE: "
OFFICIAL_API_FIXTURES = {
    "Lotto649Result": "api_big_lotto.json",
    "SuperLotto638Result": "api_power_lotto.json",
    "Daily539Result": "api_daily_539.json",
}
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


@dataclass(frozen=True)
class RelabelCandidate:
    game: str
    number: str
    draw: Draw
    previous_row: tuple[object, ...]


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


def _scheduler_database_path() -> Path:
    """Resolve the scheduler database location only for scheduler operations."""
    return Path.home() / "Library/Application Support/LottoLab/lottolab.db"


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


def load_official_source(source_path: Path) -> dict[tuple[str, str], Draw]:
    """Public wrapper for loading a staged official source database."""
    return _load_official(source_path)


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


def _validate_official_source(source_path: Path, target: Path) -> None:
    _validate_source(source_path, target)
    with sqlite3.connect(source_path.resolve(strict=True).as_uri() + "?mode=ro", uri=True) as conn:
        tables = {
            row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
        }
        if "ingestion_runs" not in tables:
            raise ValueError(
                "writing from --source requires a staged database produced by "
                "tools/msa_fetch_official_draws.py"
            )
        run_rows = conn.execute(
            "SELECT lottery_type FROM ingestion_runs WHERE source_filename = ? "
            "AND operation_type = 'IMPORT' AND status = 'COMPLETED'",
            (OFFICIAL_STAGE_FILENAME,),
        ).fetchall()
        staged_games = {str(row[0]) for row in run_rows}
        if staged_games != set(GAMES):
            raise ValueError(
                "writing from --source requires a complete official API stage "
                "from tools/msa_fetch_official_draws.py"
            )
        source_names = {row[0] for row in conn.execute("SELECT DISTINCT source_name FROM draws")}
        if source_names != {OFFICIAL_API_SOURCE_NAME}:
            raise ValueError(
                "writing from --source requires every staged draw to be labeled "
                f"{OFFICIAL_API_SOURCE_NAME}"
            )


def _source_sha256(source_path: Path) -> str:
    return hashlib.sha256(source_path.read_bytes()).hexdigest()


def hash_source_file_sha256(source_path: Path) -> str:
    """Public wrapper for hashing a staged official source file."""
    return _source_sha256(source_path)


def _database_snapshot_sha256(database_path: Path) -> str:
    """Hash the logical SQLite contents, including committed WAL records."""

    uri = database_path.resolve(strict=True).as_uri() + "?mode=ro"
    digest = hashlib.sha256()
    with sqlite3.connect(uri, uri=True) as connection:
        connection.execute("PRAGMA query_only = ON")
        for statement in connection.iterdump():
            digest.update(statement.encode("utf-8"))
            digest.update(b"\n")
    return digest.hexdigest()


def _online_backup(source_path: Path, destination_path: Path) -> None:
    """Create and validate a transaction-consistent SQLite snapshot."""

    destination_path.touch(mode=0o600, exist_ok=False)
    try:
        source_uri = source_path.resolve(strict=True).as_uri() + "?mode=ro"
        source = sqlite3.connect(source_uri, uri=True)
        try:
            source.execute("PRAGMA query_only = ON")
            destination = sqlite3.connect(destination_path)
            try:
                source.backup(destination)
                quick_check = destination.execute("PRAGMA quick_check").fetchall()
                if quick_check != [("ok",)]:
                    details = "; ".join(str(row[0]) for row in quick_check)
                    raise sqlite3.DatabaseError(
                        f"SQLite backup quick_check failed for {destination_path}: {details}"
                    )
            finally:
                destination.close()
        finally:
            source.close()

        destination_path.chmod(0o600)
        with destination_path.open("rb") as backup_file:
            os.fsync(backup_file.fileno())
    except BaseException:
        destination_path.unlink(missing_ok=True)
        raise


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
    source: dict[tuple[str, str], Draw],
    game: str,
    missing: list[tuple[tuple[str, str], Draw]],
    *,
    source_name: str = SCHEDULER_SOURCE_NAME,
    source_sha256: str | None = None,
) -> DrawCsvParseResult:
    return _build_import_result(
        source,
        game=game,
        missing=missing,
        source_name=source_name,
        source_sha256=source_sha256,
    )


def _build_import_result(
    source: dict[tuple[str, str], Draw],
    *,
    game: str,
    missing: list[tuple[tuple[str, str], Draw]],
    source_name: str,
    source_sha256: str | None,
) -> DrawCsvParseResult:
    if (
        source_name in {OFFICIAL_API_SOURCE_NAME, PROJECT_DATABASE_SOURCE_NAME}
        and not source_sha256
    ):
        raise ValueError(f"{source_name} writes require the source database SHA-256")
    if source_name not in {
        SCHEDULER_SOURCE_NAME,
        OFFICIAL_API_SOURCE_NAME,
        PROJECT_DATABASE_SOURCE_NAME,
    }:
        raise ValueError(f"unsupported draw database source: {source_name}")

    rows: list[NormalizedDrawInput] = []
    for index, ((row_game, number), draw) in enumerate(missing, start=1):
        if row_game not in GAMES or row_game != game:
            raise ValueError(f"unexpected lottery type in import rows: {row_game}")
        draw_date = date.fromisoformat(draw.date)
        rows.append(
            NormalizedDrawInput(
                source_row_number=index,
                lottery_type=LotteryType(row_game),
                draw_number=number,
                draw_date=draw_date,
                main_numbers=draw.main,
                special_numbers=draw.special,
                source=(
                    f"sqlite:official-scheduler/draws/{row_game}/{number}"
                    if source_name == SCHEDULER_SOURCE_NAME
                    else f"sqlite:{source_name}/sha256:{(source_sha256 or '')[:16]}"
                    f"/draws/{row_game}/{number}"
                ),
                normalized_record_hash=normalized_draw_record_hash(
                    lottery_type=LotteryType(row_game),
                    draw_number=number,
                    draw_date_value=draw_date,
                    main_numbers=draw.main,
                    special_numbers=draw.special,
                ),
                rule_status=LotteryRuleStatus.PROVEN,
                source_name=source_name,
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
        source_filename=source_name.lower(),
        content_sha256=source_sha256 or content_hash,
        parser_version={
            SCHEDULER_SOURCE_NAME: "OFFICIAL_SCHEDULER_SYNC_V1",
            OFFICIAL_API_SOURCE_NAME: "OFFICIAL_API_STAGE_SYNC_V1",
            PROJECT_DATABASE_SOURCE_NAME: "PROJECT_CANONICAL_SYNC_V1",
        }[source_name],
        total_rows=len(rows),
        blank_rows=0,
        duplicate_input_rows=0,
        conflicting_input_rows=0,
        ignored_columns=(),
        normalized_rows=tuple(rows),
        errors=(),
    )


def build_project_import_results(
    source: dict[tuple[str, str], Draw],
    missing: list[tuple[tuple[str, str], Draw]],
    *,
    source_sha256: str,
) -> tuple[DrawCsvParseResult, ...]:
    """Build per-game append records from the canonical project database."""

    return tuple(
        build_import_result(
            source,
            game,
            [entry for entry in missing if entry[0][0] == game],
            source_name=PROJECT_DATABASE_SOURCE_NAME,
            source_sha256=source_sha256,
        )
        for game in GAMES
        if any(entry[0][0] == game for entry in missing)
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
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup = backup_dir / f"lottolab-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')}.sqlite3"
    _online_backup(target, backup)
    return backup


def _backup_live_database(target: Path, scratch_root: Path) -> Path:
    """Take a consistent SQLite snapshot while the scheduler may be reading."""

    backup_dir = scratch_root / "draw-sync-backups"
    backup_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    backup_name = f"scheduler-lottolab-{datetime.now(UTC).strftime('%Y%m%dT%H%M%S%fZ')}.sqlite3"
    backup = backup_dir / backup_name
    _online_backup(target, backup)
    return backup


def report_project_to_scheduler(
    source_path: Path,
    target_path: Path,
    *,
    quiet: bool = False,
) -> tuple[
    dict[tuple[str, str], Draw],
    list[tuple[tuple[str, str], Draw]],
    list[str],
    set[tuple[str, str]],
]:
    """Preview canonical project draws against the scheduled database."""

    _validate_source(source_path, target_path)
    target_paths = LocalDataPaths(target_path.parent, target_path)
    if not verify_schema_read_only(target_paths):
        raise ValueError("scheduler target is not an initialized, current draw database")
    source = _load_official(source_path)
    target, unknown = _read(
        target_path,
        "SELECT lottery_type,draw_number,draw_date,main_numbers_json,special_numbers_json "
        "FROM draws",
    )
    missing, conflicts = compare(source, target, GAMES)
    source_keys = set(source)
    scheduler_only = set(target) - source_keys

    if not quiet:
        print(f"SOURCE canonical project database: {source_path.resolve()}")
        print(f"TARGET scheduler database: {target_path.resolve()}")
        if unknown:
            print(f"TARGET records without draw numbers: {unknown}")
        for game in GAMES:
            source_count = sum(key[0] == game for key in source)
            target_count = sum(key[0] == game for key in target)
            missing_periods = sorted(
                number for (row_game, number), _ in missing if row_game == game
            )
            scheduler_only_periods = sorted(
                number for row_game, number in scheduler_only if row_game == game
            )
            conflict_periods = sorted(
                item.split(maxsplit=2)[1] for item in conflicts if item.startswith(f"{game} ")
            )
            print(
                f"{game}: project_periods={source_count} scheduler_periods={target_count} "
                f"to_append={len(missing_periods)} to_append_periods={json.dumps(missing_periods)} "
                f"scheduler_only={len(scheduler_only_periods)} "
                f"scheduler_only_periods={json.dumps(scheduler_only_periods)} "
                f"conflicts={len(conflict_periods)} conflict_periods={json.dumps(conflict_periods)}"
            )
    return source, missing, conflicts, scheduler_only


def execute_scheduler_sync(
    source_path: Path,
    target_path: Path,
    scratch_root: Path,
    *,
    confirm: Callable[[str], bool],
) -> tuple[int, Path | None]:
    """Append missing canonical project draws to the scheduler database."""

    source, missing, conflicts, scheduler_only = report_project_to_scheduler(
        source_path, target_path
    )
    if conflicts:
        raise ValueError("draw conflicts found; no database was written")
    if scheduler_only:
        raise ValueError(
            "scheduler database contains draws absent from the canonical project database; "
            "no database was written"
        )
    if not missing:
        print("0 new draws; scheduler database is already current")
        return 0, None

    with sqlite3.connect(target_path.resolve(strict=True).as_uri() + "?mode=ro", uri=True) as conn:
        journal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
    if str(journal_mode).casefold() != "delete":
        raise ValueError(f"scheduler database must use rollback journal mode, found {journal_mode}")

    prompt = (
        f"Append {len(missing)} canonical project draws to {target_path}? "
        "Only missing rows will be inserted. Type y to continue: "
    )
    if not confirm(prompt):
        print("Cancelled; no database was written")
        return 0, None

    inserted = 0
    backup: Path | None = None
    with _write_guard(target_path):
        current_source, current_missing, current_conflicts, current_scheduler_only = (
            report_project_to_scheduler(source_path, target_path, quiet=True)
        )
        if current_conflicts:
            raise ValueError("draw conflicts appeared during confirmation; no database was written")
        if current_scheduler_only:
            raise ValueError(
                "scheduler-only draws appeared during confirmation; no database was written"
            )
        if current_source != source or current_missing != missing:
            raise ValueError(
                "project or scheduler database changed during confirmation; "
                "rerun the preview before writing"
            )
        if not current_missing:
            print("0 new draws; scheduler database is already current")
            return 0, None

        backup = _backup_live_database(target_path, scratch_root)
        source_sha256 = _source_sha256(source_path)
        repository = SQLiteDrawDataRepository(LocalDataPaths(target_path.parent, target_path))
        for result in build_project_import_results(
            current_source,
            current_missing,
            source_sha256=source_sha256,
        ):
            game_missing = [
                entry
                for entry in current_missing
                if entry[0][0] == result.normalized_rows[0].lottery_type.value
            ]
            try:
                commit = repository.apply_valid_import(result)
                _verify_readback(target_path, dict(game_missing))
            except Exception as exc:
                raise RuntimeError(
                    f"scheduler sync stopped after {inserted} inserted draws; "
                    f"the operation is append-only and can be previewed again. "
                    f"Consistent pre-write backup retained at {backup}"
                ) from exc
            inserted += commit.inserted_count
    return inserted, backup


def _restore_database(target: Path, backup: Path) -> None:
    temporary = target.with_name(f".{target.name}.{uuid.uuid4().hex}.restore")
    _online_backup(backup, temporary)
    os.replace(temporary, target)


class _OfflineOfficialFixture:
    def __init__(self, directory: Path) -> None:
        self.directory = directory.resolve(strict=True)

    def page(self) -> bytes:
        return self._read("result_all.html", OFFICIAL_PAGE_MAX_BYTES)

    def api(self, url: str) -> bytes:
        endpoint = urlsplit(url).path.rsplit("/", maxsplit=1)[-1]
        fixture_name = OFFICIAL_API_FIXTURES.get(endpoint)
        if fixture_name is None:
            raise ValueError(f"no offline fixture for official API endpoint {endpoint!r}")
        return self._read(fixture_name, MAX_RESPONSE_BYTES)

    def _read(self, filename: str, maximum_bytes: int) -> bytes:
        path = self.directory / filename
        if not path.is_file():
            raise FileNotFoundError(f"official draw fixture is missing: {path}")
        if path.stat().st_size > maximum_bytes:
            raise ValueError(f"official draw fixture exceeds its size limit: {path}")
        return path.read_bytes()


def _official_draws_from_database(
    database_path: Path,
) -> dict[LotteryType, tuple[OfficialDraw, ...]]:
    if not database_path.is_file():
        raise FileNotFoundError(f"draw database does not exist: {database_path}")
    database_uri = f"{database_path.resolve(strict=True).as_uri()}?mode=ro"
    grouped: dict[LotteryType, list[OfficialDraw]] = {game: [] for game in RULES}
    placeholders = ",".join("?" for _ in RULES)
    query = (
        "SELECT lottery_type, draw_number, draw_date, main_numbers_json, "
        "special_numbers_json FROM draws WHERE lottery_type IN ("
        + placeholders
        + ") ORDER BY draw_date, CAST(draw_number AS INTEGER)"
    )
    with sqlite3.connect(database_uri, uri=True) as connection:
        connection.execute("PRAGMA query_only = ON")
        for raw_game, raw_number, raw_date, raw_main, raw_special in connection.execute(
            query, tuple(game.value for game in RULES)
        ):
            game = LotteryType(str(raw_game))
            decoded = _decode(str(raw_date), str(raw_main), str(raw_special))
            if decoded is None:
                raise ValueError(f"{game.value} {raw_number} has no draw numbers")
            grouped[game].append(
                OfficialDraw(
                    lottery_type=game,
                    draw_number=str(raw_number),
                    draw_date=date.fromisoformat(decoded.date),
                    main_numbers=decoded.main,
                    special_numbers=decoded.special,
                )
            )
    return {game: tuple(rows) for game, rows in grouped.items()}


def _official_sync_plan(
    database_path: Path,
    *,
    as_of: date,
    fixture: _OfflineOfficialFixture | None,
) -> tuple[dict[tuple[str, str], Draw], str]:
    paths = LocalDataPaths(database_path.parent, database_path)
    if not verify_schema_read_only(paths):
        raise ValueError("target is not an initialized, current draw database")
    existing = _official_draws_from_database(database_path)
    if fixture is None:
        page_request = Request(
            OFFICIAL_RESULTS_URL,
            headers={
                "Accept": "text/html",
                "User-Agent": "LottoLab/0.1 (+official-draw-sync)",
            },
            method="GET",
        )
        with urlopen(page_request, timeout=15) as response:
            page_bytes = response.read(OFFICIAL_PAGE_MAX_BYTES + 1)
        if len(page_bytes) > OFFICIAL_PAGE_MAX_BYTES:
            raise ValueError("official result page exceeds its size limit")
        provider = TaiwanLotteryDrawProvider()
    else:
        page_bytes = fixture.page()
        provider = TaiwanLotteryDrawProvider(transport=fixture.api)

    page_latest = parse_official_result_page(page_bytes.decode("utf-8-sig"))
    candidates: dict[LotteryType, tuple[OfficialDraw, ...]] = {}
    for game in RULES:
        prior = existing[game]
        if not prior:
            raise ValueError(f"{game.value} target has no draw period to anchor the update")
        anchor = max(prior, key=lambda draw: (draw.draw_date, draw.draw_number))
        date_from = anchor.draw_date + timedelta(days=1)
        if date_from > as_of:
            candidates[game] = ()
            continue
        response = provider.fetch_draws(
            lottery_type=game,
            date_from=date_from,
            date_to=as_of,
        )
        if response.provider_id != OFFICIAL_API_SOURCE_NAME:
            raise ValueError("official API provider identity changed")
        candidates[game] = tuple(
            provider_draw_to_official(record) for record in response.records
        )

    updates = validate_increment(existing, candidates, page_latest, as_of=as_of)
    source: dict[tuple[str, str], Draw] = {}
    serializable_updates: dict[str, list[dict[str, object]]] = {}
    for game, records in updates.items():
        serializable_updates[game.value] = []
        for record in records:
            source[(game.value, record.draw_number)] = Draw(
                record.draw_date.isoformat(),
                record.main_numbers,
                record.special_numbers,
            )
            serializable_updates[game.value].append(
                {
                    "draw_number": record.draw_number,
                    "draw_date": record.draw_date.isoformat(),
                    "main_numbers": list(record.main_numbers),
                    "special_numbers": list(record.special_numbers),
                }
            )
    payload: dict[str, object] = {
        "page_url": OFFICIAL_RESULTS_URL,
        "page_sha256": hashlib.sha256(page_bytes).hexdigest(),
        "page_latest": {
            game.value: {
                "draw_number": draw.draw_number,
                "draw_date": draw.draw_date.isoformat(),
                "main_numbers": list(draw.main_numbers),
                "special_numbers": list(draw.special_numbers),
            }
            for game, draw in page_latest.items()
        },
        "api_updates": serializable_updates,
    }
    canonical_payload = json.loads(json.dumps(payload, ensure_ascii=False, sort_keys=True))
    source_sha256 = hashlib.sha256(
        json.dumps(
            canonical_payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
    ).hexdigest()
    return source, source_sha256


def _report_official_sync(
    database_path: Path,
    source: dict[tuple[str, str], Draw],
) -> tuple[list[tuple[tuple[str, str], Draw]], list[str]]:
    target, unknown = _read(
        database_path,
        "SELECT lottery_type,draw_number,draw_date,main_numbers_json,special_numbers_json "
        "FROM draws WHERE lottery_type IN ('BIG_LOTTO','DAILY_539','POWER_LOTTO')",
    )
    if unknown:
        raise ValueError(f"target has {unknown} draw rows without complete numbers")
    missing, conflicts = compare(source, target, GAMES)
    if conflicts:
        raise ValueError("official records conflict with existing periods: " + "; ".join(conflicts))
    print(f"SOURCE Taiwan Lottery official page: {OFFICIAL_RESULTS_URL}")
    print(f"TARGET database: {database_path.resolve()}")
    for game in GAMES:
        periods = sorted(number for (kind, number), _draw in missing if kind == game)
        print(f"{game}: to_append={len(periods)} periods={json.dumps(periods)}")
    return missing, conflicts


def _run_official_sync(
    database_path: Path,
    *,
    as_of: date,
    apply: bool,
    fixture_directory: Path | None,
    project_root: Path,
) -> int:
    fixture = _OfflineOfficialFixture(fixture_directory) if fixture_directory else None
    if apply and fixture is not None:
        raise ValueError("--apply cannot write results read from an offline fixture")
    canonical_target = project_database_directory().resolve() / "lottolab.db"
    if apply and (
        database_path.is_symlink()
        or database_path.absolute() != canonical_target
        or database_path.resolve(strict=True) != canonical_target
    ):
        raise ValueError("--apply can write only the canonical project draw database")
    source, source_sha256 = _official_sync_plan(
        database_path,
        as_of=as_of,
        fixture=fixture,
    )
    missing, _conflicts = _report_official_sync(database_path, source)
    if not apply:
        print("PREVIEW only; no database was written")
        return 0
    count, backup = execute_sync(
        source,
        database_path,
        project_root / ".task-data" / "_scratch" / "draw-sync",
        confirm=confirm_interactively,
        source_name=OFFICIAL_API_SOURCE_NAME,
        source_sha256=source_sha256,
    )
    if backup is not None:
        print(f"Appended {count} draws; backup: {backup}")
    elif not missing:
        print("0 new draws; database is already current")
    return 0


def unreachable_reason(error: BaseException) -> str | None:
    """Say why the official site could not be reached; ``None`` for any other failure.

    An HTTP status, a bad response, a data conflict or a local file error is not
    "unreachable".
    """

    if isinstance(error, DrawProviderTLSVerificationError):
        return "TLS_VERIFICATION"
    if isinstance(error, DrawProviderUnavailableError):
        cause = error.__cause__
        return None if cause is None else unreachable_reason(cause)
    if isinstance(error, HTTPError | BrokenPipeError):
        return None
    if isinstance(error, URLError):
        # urlopen wraps every failure to connect (DNS, refused, reset, time-out) this way.
        reason: object = error.reason
        if isinstance(reason, ssl.SSLCertVerificationError):
            return "TLS_VERIFICATION"
        return "NETWORK" if isinstance(reason, OSError) else None
    if isinstance(error, ssl.SSLCertVerificationError):
        return "TLS_VERIFICATION"
    if isinstance(error, TimeoutError | ConnectionError | ssl.SSLError):
        return "NETWORK"
    return None


def _print_failure(error: BaseException) -> None:
    print(f"ERROR: {error}", file=sys.stderr)
    reason = unreachable_reason(error)
    if reason is not None:
        print(f"{UNREACHABLE_MARKER}{reason}", file=sys.stderr)


def confirm_interactively(prompt: str) -> bool:
    return input(prompt) == "y"


def execute_sync(
    source: dict[tuple[str, str], Draw],
    target: Path,
    scratch_root: Path,
    *,
    confirm: Callable[[str], bool],
    verify: Callable[[Path, dict[tuple[str, str], Draw]], None] = _verify_readback,
    source_path: Path | None = None,
    source_name: str = SCHEDULER_SOURCE_NAME,
    source_sha256: str | None = None,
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
        digest = source_sha256 or _source_sha256(source_path)
        details = [f"Source: {source_path.resolve()}", f"Source SHA-256: {digest}"]
        for game in GAMES:
            numbers = sorted(key[1] for key, _ in missing if key[0] == game)
            span = f"{numbers[0]}-{numbers[-1]}" if numbers else "none"
            details.append(f"{game}: {len(numbers)} new draws; range: {span}")
        prompt = "\n".join(details) + "\n" + prompt
    if not confirm(prompt):
        print("Cancelled; no database was written")
        return 0, None
    with _write_guard(target):
        backup = _backup_database(target, scratch_root)
        backup_digest = _database_snapshot_sha256(backup)
        try:
            by_game = {
                game: [(key, draw) for key, draw in missing if key[0] == game] for game in GAMES
            }
            for game, rows in by_game.items():
                if rows:
                    result = build_import_result(
                        source,
                        game,
                        rows,
                        source_name=source_name,
                        source_sha256=source_sha256,
                    )
                    repository = SQLiteDrawDataRepository(paths)
                    repository.apply_valid_import(result)
            expected = {key: draw for key, draw in missing}
            verify(target, expected)
            return len(missing), backup
        except Exception as exc:
            _restore_database(target, backup)
            restored_hash = _database_snapshot_sha256(target)
            if restored_hash != backup_digest:
                raise RuntimeError(
                    "read-back failed and database restoration verification failed"
                ) from exc
            raise


def _target_draw_snapshot(
    target_path: Path,
) -> tuple[tuple[str, ...], dict[tuple[str, str], tuple[object, ...]]]:
    with sqlite3.connect(target_path.resolve(strict=True).as_uri() + "?mode=ro", uri=True) as conn:
        columns = tuple(str(row[1]) for row in conn.execute("PRAGMA table_info(draws)"))
        required = {
            "lottery_type",
            "draw_number",
            "draw_date",
            "main_numbers_json",
            "special_numbers_json",
            "source_name",
            "source_reference",
            "updated_at",
        }
        missing = required - set(columns)
        if missing:
            raise ValueError(f"target draws table missing columns: {', '.join(sorted(missing))}")
        rows = {
            (str(row[columns.index("lottery_type")]), str(row[columns.index("draw_number")])): row
            for row in conn.execute("SELECT * FROM draws")
        }
    return columns, rows


def _plan_source_relabel(
    source_path: Path,
    target_path: Path,
    scheduler_path: Path,
) -> tuple[str, tuple[str, ...], dict[tuple[str, str], tuple[object, ...]], list[RelabelCandidate]]:
    _validate_official_source(source_path, target_path)
    if scheduler_path.resolve() == target_path.resolve():
        raise ValueError("scheduler source database and target database must be different files")
    source = _load_official(source_path)
    scheduler, _ = _read(
        scheduler_path,
        "SELECT lottery_type,draw_number,draw_date,main_numbers_json,special_numbers_json "
        "FROM draws",
    )
    columns, target_rows = _target_draw_snapshot(target_path)
    indices = {column: columns.index(column) for column in columns}
    candidates: list[RelabelCandidate] = []
    for (game, number), row in sorted(target_rows.items()):
        if row[indices["source_name"]] != SCHEDULER_SOURCE_NAME:
            continue
        if game not in GAMES:
            continue
        current_draw = _decode(
            str(row[indices["draw_date"]]),
            str(row[indices["main_numbers_json"]]),
            str(row[indices["special_numbers_json"]]),
        )
        source_draw = source.get((game, number))
        if current_draw is None or source_draw != current_draw:
            continue
        scheduler_draw = scheduler.get((game, number))
        if scheduler_draw is None:
            if (game, number) in scheduler:
                continue
        elif (
            scheduler_draw.main == current_draw.main
            and scheduler_draw.special == current_draw.special
        ):
            continue
        candidates.append(RelabelCandidate(game, number, current_draw, row))
    return _source_sha256(source_path), columns, target_rows, candidates


def relabel_source(
    source_path: Path,
    target_path: Path,
    scheduler_path: Path,
    scratch_root: Path,
    *,
    confirm: Callable[[str], bool] | None = None,
) -> tuple[int, Path | None]:
    source_sha256, columns, target_rows, candidates = _plan_source_relabel(
        source_path, target_path, scheduler_path
    )
    print(f"SOURCE official API stage: {source_path.resolve()}")
    print(f"SOURCE SHA-256: {source_sha256}")
    print(f"TARGET database: {target_path.resolve()}")
    for game in GAMES:
        game_candidates = [candidate for candidate in candidates if candidate.game == game]
        print(f"{game}: {len(game_candidates)} eligible")
        for candidate in game_candidates:
            print(
                f"  {candidate.number} {candidate.draw.date} "
                f"main={list(candidate.draw.main)} special={list(candidate.draw.special)}"
            )
    if confirm is None or not candidates:
        return len(candidates), None

    with sqlite3.connect(target_path.as_uri() + "?mode=ro", uri=True) as connection:
        journal_mode = connection.execute("PRAGMA journal_mode").fetchone()[0]
    if journal_mode.casefold() != "delete":
        raise ValueError(f"database must use rollback journal mode, found {journal_mode}")
    if target_path.resolve() == project_database_directory().resolve() / "lottolab.db":
        registry = verify_registry(project_database_directory().parent.parent)
        if registry.status != "OK":
            raise ValueError(f"database registry verification failed: {registry.status}")
        require_project_database_write_ready(target_path)
    prompt = (
        f"Relabel {len(candidates)} draws in {target_path}? Only source_name, "
        f"source_reference and updated_at will change. Backup will be written under "
        f"{scratch_root / 'draw-sync-backups'}. Type y to continue: "
    )
    if not confirm(prompt):
        print("Cancelled; no database was written")
        return 0, None

    updated_at = datetime.now(UTC).isoformat()
    candidate_keys = {(candidate.game, candidate.number) for candidate in candidates}
    index = {column: columns.index(column) for column in columns}
    backup: Path | None = None
    with _write_guard(target_path):
        backup = _backup_database(target_path, scratch_root)
        backup_digest = _database_snapshot_sha256(backup)
        try:
            with sqlite3.connect(target_path) as conn:
                conn.execute("BEGIN IMMEDIATE")
                for candidate in candidates:
                    previous = candidate.previous_row
                    source_reference = (
                        f"sqlite:{OFFICIAL_API_SOURCE_NAME}/sha256:{source_sha256[:16]}"
                        f"/draws/{candidate.game}/{candidate.number}"
                    )
                    cursor = conn.execute(
                        "UPDATE draws SET source_name = ?, source_reference = ?, updated_at = ? "
                        "WHERE lottery_type = ? AND draw_number = ? AND source_name = ? "
                        "AND source_reference IS ? AND draw_date = ? AND main_numbers_json = ? "
                        "AND special_numbers_json = ? AND updated_at = ?",
                        (
                            OFFICIAL_API_SOURCE_NAME,
                            source_reference,
                            updated_at,
                            candidate.game,
                            candidate.number,
                            SCHEDULER_SOURCE_NAME,
                            previous[index["source_reference"]],
                            previous[index["draw_date"]],
                            previous[index["main_numbers_json"]],
                            previous[index["special_numbers_json"]],
                            previous[index["updated_at"]],
                        ),
                    )
                    if cursor.rowcount != 1:
                        raise RuntimeError(
                            "target row changed while relabeling: "
                            f"{candidate.game} {candidate.number}"
                        )
                conn.commit()
            after_columns, after_rows = _target_draw_snapshot(target_path)
            if after_columns != columns or set(after_rows) != set(target_rows):
                raise RuntimeError("target draw rows changed while relabeling")
            allowed_columns = {"source_name", "source_reference", "updated_at"}
            for key, before_row in target_rows.items():
                after_row = after_rows[key]
                for column, before_value, after_value in zip(
                    columns, before_row, after_row, strict=True
                ):
                    if (
                        key not in candidate_keys or column not in allowed_columns
                    ) and after_value != before_value:
                        raise RuntimeError(
                            f"unexpected target field change while relabeling: {key} {column}"
                        )
                if key in candidate_keys:
                    if after_row[index["source_name"]] != OFFICIAL_API_SOURCE_NAME:
                        raise RuntimeError(f"source label verification failed for {key}")
                    expected_reference = (
                        f"sqlite:{OFFICIAL_API_SOURCE_NAME}/sha256:{source_sha256[:16]}"
                        f"/draws/{key[0]}/{key[1]}"
                    )
                    if after_row[index["source_reference"]] != expected_reference:
                        raise RuntimeError(f"source reference verification failed for {key}")
                    if after_row[index["updated_at"]] != updated_at:
                        raise RuntimeError(f"updated_at verification failed for {key}")
            print(f"Relabeled {len(candidates)} draws; backup: {backup}")
            return len(candidates), backup
        except Exception as exc:
            _restore_database(target_path, backup)
            restored_hash = _database_snapshot_sha256(target_path)
            if restored_hash != backup_digest:
                raise RuntimeError(
                    "relabel failed and database restoration verification failed"
                ) from exc
            raise


def fixture_transport(directory: Path) -> Callable[[str], bytes]:
    """Serve recorded official API bodies named ``<Endpoint>.json`` instead of the network."""

    root = directory.resolve(strict=True)

    def transport(url: str) -> bytes:
        endpoint = urlsplit(url).path.rsplit("/", maxsplit=1)[-1]
        path = root / f"{endpoint}.json"
        if not path.is_file():
            raise ValueError(f"no offline fixture for official endpoint {endpoint}: {path}")
        if path.stat().st_size > MAX_RESPONSE_BYTES:
            raise ValueError(f"offline fixture exceeds the response size limit: {path}")
        return path.read_bytes()

    return transport


def _stored_official_draws(target: Path) -> dict[LotteryType, tuple[StoredDraw, ...]]:
    stored, unknown = _read(
        target,
        "SELECT lottery_type,draw_number,draw_date,main_numbers_json,special_numbers_json "
        "FROM draws",
    )
    if unknown:
        raise ValueError(f"target has {unknown} draws without numbers")
    grouped: dict[LotteryType, list[StoredDraw]] = {LotteryType(game): [] for game in GAMES}
    for (game, number), draw in stored.items():
        if game in GAMES and draw is not None:
            grouped[LotteryType(game)].append(
                StoredDraw(number, date.fromisoformat(draw.date), draw.main, draw.special)
            )
    return {game: tuple(rows) for game, rows in grouped.items()}


def plan_official_sync(
    target: Path,
    *,
    as_of: date,
    transport: Callable[[str], bytes] | None,
) -> tuple[dict[tuple[str, str], Draw], str]:
    """Read official results from each game's latest stored draw and validate them."""

    if not verify_schema_read_only(LocalDataPaths(target.parent, target)):
        raise ValueError("target is not an initialized, current draw database")
    provider = TaiwanLotteryDrawProvider(transport=transport)
    increments = fetch_increment(provider, _stored_official_draws(target), as_of=as_of)
    source: dict[tuple[str, str], Draw] = {}
    for game, records in increments.items():
        for record in records:
            source[(game.value, record.draw_number)] = Draw(
                record.draw_date.isoformat(), record.main_numbers, record.special_numbers
            )
    canonical = json.dumps(
        {
            "as_of": as_of.isoformat(),
            "draws": [
                [game, number, draw.date, list(draw.main), list(draw.special)]
                for (game, number), draw in sorted(source.items())
            ],
        },
        separators=(",", ":"),
        sort_keys=True,
    )
    return source, hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def run_official_sync(
    target: Path,
    scratch_root: Path,
    *,
    as_of: date,
    transport: Callable[[str], bytes] | None,
    confirm: Callable[[str], bool] | None,
) -> int:
    """Preview official draws missing from ``target``; append them only when confirmed."""

    offline = transport is not None
    if confirm is not None and offline:
        raise ValueError("offline fixtures are preview-only; nothing was written")
    source, digest = plan_official_sync(target, as_of=as_of, transport=transport)
    print(
        "SOURCE Taiwan Lottery official API"
        + (" (OFFLINE FIXTURE, not live results)" if offline else "")
    )
    print(f"TARGET database: {target.resolve()}")
    print(f"AS OF: {as_of.isoformat()}  batch SHA-256: {digest}")
    for game in GAMES:
        rows = sorted((key, draw) for key, draw in source.items() if key[0] == game)
        print(f"{game}: {len(rows)} new draws")
        for (_, number), draw in rows:
            print(f"  {number} {draw.date} main={list(draw.main)} special={list(draw.special)}")
    if confirm is None:
        print("PREVIEW only; no database was written")
        return len(source)
    count, backup = execute_sync(
        source,
        target,
        scratch_root,
        confirm=confirm,
        source_name=OFFICIAL_API_SOURCE_NAME,
        source_sha256=digest,
    )
    if backup is not None:
        print(f"Appended {count} draws; backup: {backup}")
    return count


def database_latest_by_game(database_path: Path) -> dict[str, tuple[str, str]]:
    """Return each game's latest stored period and date using numeric period order."""

    with sqlite3.connect(f"file:{database_path.resolve()}?mode=ro", uri=True) as connection:
        rows = connection.execute(
            "SELECT lottery_type, draw_number, draw_date FROM draws "
            "WHERE lottery_type IN (?, ?, ?)",
            GAMES,
        ).fetchall()
    latest: dict[str, tuple[str, str]] = {}
    for game in GAMES:
        periods = [
            (int(str(number)), str(number), str(draw_date))
            for kind, number, draw_date in rows
            if kind == game
        ]
        if periods:
            _, number, draw_date = max(periods)
            latest[game] = (number, draw_date)
    return latest


def owner_sync_precheck(project_root: Path, target: Path) -> str | None:
    """Reject active imports, unfinished batch checks, or an already writable target."""

    try:
        queue = import_queue_status(project_root)
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
        return f"無法確認正式回測庫匯入狀態: {exc}; 同步未開始。"
    active = queue.get("active_runs")
    uncertain = queue.get("uncertain_runs")
    if active or uncertain:
        return "正式回測庫匯入正在執行或狀態不明; 同步未開始。"
    recovery = queue.get("batch_recovery")
    recovery_data = cast(dict[str, object], recovery) if isinstance(recovery, dict) else {}
    if recovery_data.get("blocks_import") is True:
        marker = str(recovery_data.get("marker", "MERGE_PENDING.json"))
        return f"存在待整批檢查標記 {marker}; 同步未開始。"

    registry_path = target.parent / "database-locations.json"
    try:
        document: dict[str, object] = json.loads(registry_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return f"無法安全讀取寫入權限登記: {exc}; 同步未開始。"
    writable = document.get("writable_databases")
    if not isinstance(writable, list):
        return "寫入權限登記格式無效; 同步未開始。"
    writable_values = cast(list[object], writable)
    if any(not isinstance(item, str) for item in writable_values):
        return "寫入權限登記格式無效; 同步未開始。"
    if target.name in writable_values:
        return f"{target.name} 原本已開啟寫入權限, 可能有人正在使用; 同步未開始。"
    expected_target = project_root / "data" / "databases" / "lottolab.db"
    if target.absolute() != expected_target.absolute() or target.is_symlink():
        return "目標不是正式專案資料庫; 同步未開始。"
    return None


def import_queue_status(project_root: Path) -> dict[str, Any]:
    """Read official import queue status without importing its heavy merge module."""

    queue_tool = project_root / "tools" / "msa_import_queue.py"
    completed = subprocess.run(
        [sys.executable, "-B", str(queue_tool), "status"],
        cwd=project_root,
        capture_output=True,
        check=False,
        text=True,
        timeout=30,
    )
    if completed.returncode != 0:
        raise RuntimeError(
            "msa_import_queue.py status returned "
            f"{completed.returncode}: {completed.stderr.strip()}"
        )
    value: object = json.loads(completed.stdout)
    if not isinstance(value, dict):
        raise ValueError("import queue status is not an object")
    return cast(dict[str, Any], value)


def _registered_writable_state(target: Path) -> bool | None:
    """Read whether the canonical database is registered writable, or return unknown."""

    try:
        value: object = json.loads(
            (target.parent / "database-locations.json").read_text(encoding="utf-8")
        )
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return None
    if not isinstance(value, dict):
        return None
    document = cast(dict[str, object], value)
    writable = document.get("writable_databases")
    if not isinstance(writable, list):
        return None
    names = cast(list[object], writable)
    if any(not isinstance(name, str) for name in names):
        return None
    return target.name in names


def owner_sync(project_root: Path, target: Path) -> int:
    """Preview, preserve three separate confirmations, and always offer to close writes."""

    reason = owner_sync_precheck(project_root, target)
    if reason is not None:
        print(f"ERROR: {reason}", file=sys.stderr)
        return 1

    before = database_latest_by_game(target)
    preview_source, preview_sha256 = _official_sync_plan(
        target,
        as_of=datetime.now(ZoneInfo("Asia/Taipei")).date(),
        fixture=None,
    )
    _report_official_sync(target, preview_source)
    print(
        f"AS OF: {datetime.now(ZoneInfo('Asia/Taipei')).date().isoformat()}  "
        f"batch SHA-256: {preview_sha256}"
    )
    print("PREVIEW only; no database was written")
    if not preview_source:
        print("沒有新開獎; 未開啟寫入權限, 未變更登記或紀錄。")
        return 0

    command_base = [
        sys.executable,
        "-c",
        "from lottolab.interfaces.cli.main import app; app()",
    ]
    add_command = [*command_base, "db-registry", "add-writable", target.name]
    remove_command = [*command_base, "db-registry", "remove-writable", target.name]
    permission_attempted = False
    result = 1
    try:
        print("第一個 y: 確認開啟正式資料庫寫入權限。")
        permission_attempted = True
        added = subprocess.run(add_command, cwd=project_root, check=False)
        if added.returncode != 0:
            print("開啟權限未完成; 資料庫維持唯讀。")
            return added.returncode
        print("第二個 y: 確認正式開獎資料同步寫入。")
        current_source, current_sha256 = _official_sync_plan(
            target,
            as_of=datetime.now(ZoneInfo("Asia/Taipei")).date(),
            fixture=None,
        )
        _report_official_sync(target, current_source)
        count, backup = execute_sync(
            current_source,
            target,
            project_root / ".task-data" / "_scratch" / "draw-sync",
            confirm=confirm_interactively,
            source_name=OFFICIAL_API_SOURCE_NAME,
            source_sha256=current_sha256,
        )
        if current_source and backup is None:
            print("同步確認未接受; 不寫入, 將關閉寫入權限。")
            result = 1
        else:
            if backup is not None:
                print(f"Appended {count} draws; backup: {backup}")
            result = 0
    except KeyboardInterrupt:
        print("收到 Ctrl-C; 將進入關閉寫入權限步驟。", file=sys.stderr)
        result = 130
    except BaseException as exc:
        print(f"同步流程出錯: {exc}", file=sys.stderr)
        result = 1
    finally:
        writable_state = _registered_writable_state(target) if permission_attempted else False
        if writable_state is not False:
            print("第三個 y: 確認關閉正式資料庫寫入權限。")
            try:
                removed = subprocess.run(remove_command, cwd=project_root, check=False)
                if removed.returncode != 0 or _registered_writable_state(target) is not False:
                    print(
                        "ERROR: 寫入權限未能確認關閉。請直接貼上: "
                        + shlex.join(remove_command),
                        file=sys.stderr,
                    )
                    result = result or removed.returncode or 1
                elif result == 0:
                    after = database_latest_by_game(target)
                    for game in GAMES:
                        old = before.get(game, ("未知", "未知"))[0]
                        new = after.get(game, ("未知", "未知"))[0]
                        print(f"{game}: {old} → {new}")
                    print("結算前瞻預測: tools/msa_weekly_cycle.py --read-only-local-preview")
            except BaseException as exc:
                print(
                    f"ERROR: 關閉寫入權限步驟出錯: {exc}。請直接貼上: "
                    + shlex.join(remove_command),
                    file=sys.stderr,
                )
                result = result or 1
    return result


def _owner_status(project_root: Path, target: Path) -> int:
    """Print read-only local latest periods, dates, official increments, and registry state."""

    try:
        latest = database_latest_by_game(target)
        source, _ = plan_official_sync(
            target,
            as_of=datetime.now(ZoneInfo("Asia/Taipei")).date(),
            transport=None,
        )
        registry_path = target.parent / "database-locations.json"
        registry_document: object = json.loads(registry_path.read_text(encoding="utf-8"))
        if not isinstance(registry_document, dict):
            raise ValueError("database registry is not an object")
        registry_data = cast(dict[str, object], registry_document)
        writable = registry_data.get("writable_databases")
        if not isinstance(writable, list):
            raise ValueError("writable_databases is not a list")
        writable_names = cast(list[object], writable)
    except BaseException as exc:
        reason = unreachable_reason(exc)
        if reason == "TLS_VERIFICATION":
            cause = "官網憑證驗證失敗"
        elif reason == "NETWORK":
            cause = "網路連線失敗"
        elif isinstance(exc, (ValueError, UnicodeDecodeError)):
            cause = "官網格式或資料驗證改變"
        else:
            cause = "資料庫或本機讀取失敗"
        print(f"ERROR: {cause}: {exc}", file=sys.stderr)
        print("受限環境常見網路或憑證失敗; 本次沒有寫入。", file=sys.stderr)
        return 1
    print("唯讀狀態; 未修改資料庫、登記或變更紀錄。")
    for game in GAMES:
        number, draw_date = latest.get(game, ("無資料", "無資料"))
        count = sum(1 for kind, _ in source if kind == game)
        print(f"{game}: 最新期號={number} 開獎日={draw_date} 官網可補={count} 期")
        print(f"正式資料庫寫入權限={'開' if target.name in writable_names else '關'}")
    return 0


def main() -> int:
    version_status = check_official_tool_version("msa_sync_draws", tool_path=Path(__file__))
    if version_status:
        return version_status
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--execute",
        "--apply",
        dest="execute",
        action="store_true",
        help="write after terminal confirmation (alias: --apply)",
    )
    parser.add_argument(
        "--database",
        type=Path,
        help=(
            "with --official: draw database to preview; writes remain limited to "
            "the canonical database"
        ),
    )
    parser.add_argument(
        "--as-of",
        type=date.fromisoformat,
        help="optional YYYY-MM-DD end date, mainly for reproducible offline previews",
    )
    parser.add_argument(
        "--offline-fixture-dir",
        type=Path,
        help="read captured official page/API fixtures instead of using the network",
    )
    parser.add_argument(
        "--fixture-dir",
        type=Path,
        help="with --official: read recorded API endpoint JSON responses (preview only)",
    )
    source_group = parser.add_mutually_exclusive_group()
    source_group.add_argument(
        "--source", type=Path, help="official API stage SQLite database to append to project"
    )
    source_group.add_argument(
        "--sync-scheduler",
        action="store_true",
        help="preview appending canonical project draws to the scheduler database",
    )
    source_group.add_argument(
        "--relabel-source",
        type=Path,
        help="preview or relabel scheduler-labeled rows from an official API stage",
    )
    source_group.add_argument(
        "--official",
        action="store_true",
        help="fetch and validate official Taiwan Lottery results, then preview missing periods",
    )
    parser.add_argument(
        "--owner-sync",
        action="store_true",
        help="preview, then confirm permission, official sync, and permission closure",
    )
    parser.add_argument(
        "--status",
        action="store_true",
        help="read-only local latest periods, official increments, and write permission",
    )
    args = parser.parse_args()
    if args.owner_sync and args.status:
        parser.error("--owner-sync and --status are separate commands")
    if args.owner_sync or args.status:
        if args.official or args.execute or args.database is not None or args.as_of is not None:
            parser.error("--owner-sync and --status do not combine with --official options")
        if args.fixture_dir is not None or args.offline_fixture_dir is not None:
            parser.error("--owner-sync and --status require the live official provider")
        project = _project_root()
        target = project / "data" / "databases" / "lottolab.db"
        return _owner_status(project, target) if args.status else owner_sync(project, target)
    if args.official and (
        args.sync_scheduler
        or args.source is not None
        or args.relabel_source is not None
    ):
        parser.error("--official cannot be combined with scheduler or staged-source modes")
    if not args.official and (
        args.database is not None
        or args.fixture_dir is not None
        or args.offline_fixture_dir is not None
        or args.as_of is not None
    ):
        parser.error(
            "--database, --fixture-dir, --offline-fixture-dir and --as-of require --official"
        )
    if args.fixture_dir is not None and args.offline_fixture_dir is not None:
        parser.error("--fixture-dir and --offline-fixture-dir are mutually exclusive")
    if args.execute and (not sys.stdin.isatty() or not sys.stdout.isatty()):
        print("ERROR: --apply/--execute requires an interactive terminal", file=sys.stderr)
        return 1
    try:
        project = _project_root()
        directory = project / "data" / "databases"
        target = directory / "lottolab.db"
        if args.official:
            official_target = args.database if args.database is not None else target
            if args.execute and (
                args.fixture_dir is not None or args.offline_fixture_dir is not None
            ):
                raise ValueError("offline official fixtures are preview-only")
            if args.execute and (
                directory.is_symlink()
                or target.is_symlink()
                or official_target.resolve(strict=True)
                != project_database_directory().resolve() / "lottolab.db"
            ):
                raise ValueError(
                    "--database is preview-only; --apply can write only the canonical "
                    "project draw database"
                )
            if args.fixture_dir is not None:
                run_official_sync(
                    official_target,
                    project / ".task-data" / "_scratch" / "draw-sync",
                    as_of=args.as_of or datetime.now(ZoneInfo("Asia/Taipei")).date(),
                    transport=fixture_transport(args.fixture_dir),
                    confirm=None,
                )
                return 0
            return _run_official_sync(
                official_target,
                as_of=args.as_of or datetime.now(ZoneInfo("Asia/Taipei")).date(),
                apply=args.execute,
                fixture_directory=args.offline_fixture_dir,
                project_root=project,
            )
        if args.sync_scheduler or (args.source is None and args.relabel_source is None):
            canonical_source = project_database_directory().resolve() / "lottolab.db"
            if (
                directory.is_symlink()
                or target.is_symlink()
                or target.resolve() != canonical_source
            ):
                raise ValueError("source must be the canonical project lottolab.db file")
            scheduler_path = _scheduler_database_path()
            if not args.execute:
                _, _, conflicts, scheduler_only = report_project_to_scheduler(
                    target,
                    scheduler_path,
                )
                return 1 if conflicts or scheduler_only else 0
            count, backup = execute_scheduler_sync(
                target,
                scheduler_path,
                project / ".task-data" / "_scratch" / "draw-source-of-truth",
                confirm=confirm_interactively,
            )
            if backup is not None:
                print(f"Appended {count} draws; backup: {backup}")
            return 0
        if args.relabel_source is not None:
            _validate_source(args.relabel_source, target)
            _validate_official_source(args.relabel_source, target)
            canonical_target = project_database_directory().resolve() / "lottolab.db"
            if (
                directory.is_symlink()
                or target.is_symlink()
                or target.resolve() != canonical_target
            ):
                raise ValueError("write target must be the canonical lottolab.db file")
            scheduler_path = _scheduler_database_path()
            count, backup = relabel_source(
                args.relabel_source,
                target,
                scheduler_path,
                project / ".task-data" / "_scratch" / "draw-sync",
                confirm=confirm_interactively if args.execute else None,
            )
            return 0
        assert args.source is not None
        source_path = args.source
        _validate_source(source_path, directory / "lottolab.db")
        print(f"SOURCE database: {source_path.resolve()}")
        if args.execute:
            _validate_official_source(source_path, target)
        source, conflicts = report(source_path, directory)
        if conflicts:
            return 1
        if not args.execute:
            return 0
        canonical_target = project_database_directory().resolve() / "lottolab.db"
        if directory.is_symlink() or target.is_symlink() or target.resolve() != canonical_target:
            raise ValueError("write target must be the canonical lottolab.db file")
        source_sha256 = _source_sha256(source_path)
        count, backup = execute_sync(
            source,
            target,
            project / ".task-data" / "_scratch" / "draw-sync",
            confirm=confirm_interactively,
            source_path=source_path,
            source_name=OFFICIAL_API_SOURCE_NAME,
            source_sha256=source_sha256,
        )
        if backup is not None:
            print(f"Appended {count} draws; backup: {backup}")
        return 0
    except DrawProviderTLSVerificationError as exc:
        _print_failure(exc)
        return 1
    except (OSError, ValueError, RuntimeError, sqlite3.Error, KeyError) as exc:
        _print_failure(exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
