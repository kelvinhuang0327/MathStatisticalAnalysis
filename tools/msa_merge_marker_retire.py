"""Prove replay stage containment. Default to a read-only preview.

Only the marker is renamed. No draw database, replay values, or outcome
projections are needed: all periods use the same SQL-only comparison.
"""

from __future__ import annotations

import argparse
import csv
import ctypes
import fcntl
import hashlib
import json
import os
import re
import shlex
import sqlite3
import stat
import subprocess
import sys
import time
from collections import Counter, defaultdict
from collections.abc import Callable, Generator, Iterator, Sequence
from contextlib import closing, contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import NamedTuple, cast

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lottolab.infrastructure.persistence.project_database_paths import canonical_project_root
from lottolab.infrastructure.persistence.replay_backfill_lineage import (
    EXECUTION_LINEAGE_SCHEMA_DDL,
    LINEAGE_SCHEMA_DDL,
    verify_cell_lineage_schema,
    verify_execution_lineage_schema,
)
from lottolab.infrastructure.persistence.replay_backfill_store import (
    BASE_TABLES,
    SCHEMA_SQL,
    TABLES_WITH_EXECUTION_LINEAGE,
    TABLES_WITH_LINEAGE,
    SQLiteBackfillStore,
)
from tools.msa_main_freshness import check_main_freshness, check_official_tool_version
from tools.msa_space_snapshot import private_size_for_path

PENDING = "MERGE_PENDING.json"
EVIDENCE = "MERGED_EVIDENCE.json"
PROVEN = "PROVEN_MERGED"
PARTLY = "PARTLY_MERGED"
ABSENT = "NOT_IN_FORMAL"
UNKNOWN = "UNKNOWN"
BATCH = 8192
STATUS_FIELDS = ("status", "state", "eligibility", "merge_readiness")


class Refused(Exception):
    """Only fixed, non-sensitive reasons may reach the console or reports."""


class Stamp(NamedTuple):
    device: int
    inode: int
    size: int
    modified: int
    changed: int


@dataclass
class Result:
    marker: Path
    category: str = UNKNOWN
    reason: str = "invalid marker"
    runs: int = 0
    found: int = 0
    statuses: str = ""
    strategies: int | None = None
    cells: int | None = None
    stage: Path | None = None
    marker_hash: str = ""
    stage_hash: str = ""
    counts: dict[str, tuple[int, int]] = field(default_factory=dict[str, tuple[int, int]])


def stamp(file: Path, *, database: bool = False) -> Stamp:
    if not file.is_absolute() or file.resolve(strict=True) != file:
        raise Refused("non-canonical path or symlink")
    info = file.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or info.st_uid != os.getuid():
        raise Refused("unsafe file")
    if database:
        for suffix in ("-wal", "-journal", "-shm"):
            try:
                Path(str(file) + suffix).lstat()
            except FileNotFoundError:
                continue
            raise Refused("SQLite sidecar")
    return Stamp(info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)


def digest(file: Path) -> str:
    with os.fdopen(os.open(file, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def is_merge_process_command(command: str) -> bool:
    """Match the Python merge entry point without matching tests that mention it."""
    try:
        argv = shlex.split(command)
    except ValueError:
        return False
    if not argv or "python" not in Path(argv[0]).name.lower():
        return False
    for index, argument in enumerate(argv[1:], start=1):
        if (
            argument == "-m"
            and index + 1 < len(argv)
            and argv[index + 1] in {"msa_merge", "tools.msa_merge"}
        ):
            return True
        if Path(argument).name == "msa_merge.py":
            return True
    return False


def _other_merge_processes() -> list[int] | None:
    """PIDs of actual Python merge entry points, or None when process state is unknown."""
    try:
        result = subprocess.run(
            ["/bin/ps", "-A", "-ww", "-o", "pid=,ppid=,command="],
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    table: dict[int, tuple[int, str]] = {}
    for line in result.stdout.splitlines():
        fields = line.split(None, 2)
        if len(fields) == 3 and fields[0].isdigit() and fields[1].isdigit():
            table[int(fields[0])] = (int(fields[1]), fields[2])
    if result.returncode != 0 or os.getpid() not in table:
        return None
    lineage: set[int] = set()
    current = os.getpid()
    while current in table and current not in lineage:
        lineage.add(current)
        current = table[current][0]
    return sorted(
        pid
        for pid, (_parent, command) in table.items()
        if pid not in lineage and is_merge_process_command(command)
    )


def ensure_idle() -> None:
    pids = _other_merge_processes()
    if pids is None:
        raise Refused("cannot establish whether msa_merge is running")
    if pids:
        raise Refused(f"msa_merge running (PID {pids}), retry when it exits")


@contextmanager
def snapshot(formal: Path) -> Generator[Stamp]:
    # Same inode as msa_merge's exclusive lock. Never create or update a lock in data/.
    ensure_idle()
    lock = formal.parent / "locks" / f"{formal.name}.writer.lock"
    original = stamp(lock)
    with os.fdopen(os.open(lock, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
        try:
            fcntl.flock(stream, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise Refused("msa_merge writer lock busy") from exc
        if stamp(lock) != original or os.fstat(stream.fileno()).st_ino != original.inode:
            raise Refused("writer lock changed")
        before = stamp(formal, database=True)
        yield before
        if stamp(formal, database=True) != before or stamp(lock) != original:
            raise Refused("formal database or lock changed")


def uri(file: Path) -> str:
    return file.as_uri() + "?mode=ro&immutable=1"


def readonly(file: Path) -> sqlite3.Connection:
    # Marker JSON can be large. Do not retain bound blobs between queries.
    connection = sqlite3.connect(uri(file), uri=True, cached_statements=0)
    connection.execute("PRAGMA trusted_schema=OFF")
    connection.execute("PRAGMA temp_store=MEMORY")
    connection.execute("PRAGMA mmap_size=0")
    connection.execute("PRAGMA cache_size=-16384")
    connection.execute("PRAGMA query_only=ON")
    return connection


class Table(NamedTuple):
    ddl: str
    columns: tuple[str, ...]
    keys: tuple[str, ...]


def tables(db: sqlite3.Connection) -> dict[str, Table]:
    result: dict[str, Table] = {}
    for name, ddl in db.execute("SELECT name,sql FROM sqlite_schema WHERE type='table'"):
        if name not in TABLES_WITH_EXECUTION_LINEAGE:
            raise Refused("unsupported table")
        # A v1 to v2 migration quotes the renamed table and its FK reference.
        normalized = re.sub(r'"(replay_backfill_\w+)"', r"\1", ddl)
        info = db.execute(f'PRAGMA table_xinfo("{name}")').fetchall()
        columns = tuple(str(row[1]) for row in info)
        keys = tuple(str(row[1]) for row in info if row[5])
        result[name] = Table(normalized, columns, keys)
    return result


def known_schema() -> dict[str, Table]:
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(SCHEMA_SQL)
        for statement in (*LINEAGE_SCHEMA_DDL, *EXECUTION_LINEAGE_SCHEMA_DDL):
            db.execute(statement)
        return tables(db)


def checked_schema(db: sqlite3.Connection, expected: dict[str, Table]) -> dict[str, Table]:
    actual = tables(db)
    if any(expected.get(name) != value for name, value in actual.items()):
        raise Refused("unrecognized table definition")
    if db.execute("SELECT count(*) FROM sqlite_schema WHERE type='view'").fetchone()[0]:
        raise Refused("unsupported view")
    if actual.keys() == BASE_TABLES:
        SQLiteBackfillStore.verify_schema(db)
    elif actual.keys() == TABLES_WITH_LINEAGE:
        verify_cell_lineage_schema(db)
    elif actual.keys() == TABLES_WITH_EXECUTION_LINEAGE:
        verify_execution_lineage_schema(db)
    else:
        raise Refused("unsupported replay schema")
    return actual


def compare_table(db: sqlite3.Connection, name: str, table: Table) -> tuple[int, int]:
    """Return only row counts. PK lookup first, including type and NULL checks on every column."""
    keys = " AND ".join(f'f."{col}" = s."{col}"' for col in table.keys)
    same = " AND ".join(
        f'typeof(f."{col}") = typeof(s."{col}") AND f."{col}" IS s."{col}" COLLATE BINARY'
        for col in table.columns
    )
    totals = f"""
        SELECT max(s."__msa_scan_rowid"), count(*),
               count(*) FILTER (WHERE NOT EXISTS (
                   SELECT 1 FROM main."{name}" f WHERE {keys} AND {same}
               ))
        FROM ({{batch}}) s
    """
    total = different = 0
    last_rowid: int | None = None
    while True:
        where = "" if last_rowid is None else " WHERE rowid > ?"
        select = (
            f'SELECT *, rowid AS "__msa_scan_rowid" FROM stage."{name}" NOT INDEXED'
            f"{where} ORDER BY rowid LIMIT ?"
        )
        parameters = (BATCH,) if last_rowid is None else (last_rowid, BATCH)
        next_rowid, size, missing = db.execute(totals.format(batch=select), parameters).fetchone()
        total += size
        different += missing
        if size == 0 or size < BATCH:
            return total, different
        if next_rowid is None or next_rowid == last_rowid:
            raise Refused("stage row cursor did not advance")
        last_rowid = next_rowid


def check_stage(
    db: sqlite3.Connection, formal_tables: dict[str, Table], item: Result, raw: bytes
) -> None:
    assert item.stage is not None
    with closing(readonly(item.stage)) as source:
        schema = checked_schema(source, formal_tables)
    db.execute("ATTACH DATABASE ? AS stage", (uri(item.stage),))
    try:
        db.execute("PRAGMA stage.cache_size=-8192")
        db.execute("PRAGMA stage.mmap_size=0")
        # Reject a manifest covering just a subset of the source runs.
        count, matched = db.execute(
            """SELECT count(*), count(*) FILTER (WHERE run_id IN
               (SELECT value FROM json_each(?, '$.run_ids')))
               FROM stage.replay_backfill_runs""",
            (raw,),
        ).fetchone()
        item.counts = {name: compare_table(db, name, table) for name, table in schema.items()}
        if count != item.runs or matched != item.runs:
            raise Refused("manifest and stage run sets differ")
    finally:
        db.execute("DETACH DATABASE stage")


def inspect_marker(db: sqlite3.Connection, formal_tables: dict[str, Table], marker: Path) -> Result:
    item = Result(marker)
    try:
        before = stamp(marker)
        if before.size > 32 * 1024 * 1024:
            raise Refused("marker too large")
        with os.fdopen(os.open(marker, os.O_RDONLY | os.O_NOFOLLOW), "rb") as stream:
            raw = stream.read(before.size + 1)
        item.marker_hash = hashlib.sha256(raw).hexdigest()
        # Read only whitelisted management metadata, never parse a full manifest in Python.
        if not db.execute("SELECT json_valid(?)", (raw,)).fetchone()[0]:
            raise Refused("invalid JSON")
        if db.execute(
            "SELECT 1 FROM json_each(?) GROUP BY key HAVING count(*)>1 LIMIT 1", (raw,)
        ).fetchone():
            raise Refused("duplicate marker fields")
        db_path, sha, kind, strategies, cells = db.execute(
            """SELECT json_extract(?1,'$.db_path'),json_extract(?1,'$.db_sha256'),
                json_type(?1,'$.run_ids'),json_array_length(?1,'$.strategies'),
                coalesce(json_extract(?1,'$.table_rows.replay_backfill_cells'),
                         json_extract(?1,'$.table_counts.replay_backfill_cells'),
                         json_extract(?1,'$.table_row_counts.replay_backfill_cells'),
                         json_extract(?1,'$.expected_cells'))""",
            (raw,),
        ).fetchone()
        item.cells = cells if type(cells) is int else None
        item.strategies = strategies
        item.statuses = " | ".join(
            sorted(
                f"{key}={value}"
                for key, value in db.execute(
                    """SELECT key,value FROM json_each(?)
                   WHERE type='text' AND (
                       lower(key) IN (?,?,?,?)
                       OR substr(lower(key),-7)='_status'
                       OR substr(lower(key),-6)='_state'
                       OR substr(lower(key),-12)='_eligibility'
                   )""",
                    (raw, *STATUS_FIELDS),
                )
                if re.fullmatch(r"[A-Za-z0-9_]{1,80}", key)
                and re.fullmatch(r"[A-Za-z][A-Za-z0-9_ .;:/()-]{0,160}", value)
            )
        )
        if kind != "array":
            raise Refused("missing or invalid run_ids")
        item.runs, valid, item.found = db.execute(
            """SELECT count(*),
                   count(DISTINCT CASE WHEN j.type='text' AND trim(j.value)<>'' THEN j.value END),
                   count(f.run_id)
               FROM json_each(?, '$.run_ids') j LEFT JOIN main.replay_backfill_runs f
               ON f.run_id=j.value""",
            (raw,),
        ).fetchone()
        if not item.runs or item.runs != valid:
            raise Refused("empty or invalid run_ids")
        if (
            not isinstance(db_path, str)
            or not isinstance(sha, str)
            or not re.fullmatch("[a-f0-9]{64}", sha)
        ):
            raise Refused("invalid source metadata")
        declared = Path(db_path)
        if not declared.is_absolute() or ".." in declared.parts:
            raise Refused("unsafe stage path")
        if stamp(marker) != before:
            raise Refused("marker changed")
        if item.found < item.runs:
            item.category = PARTLY if item.found else ABSENT
            item.reason = "some runs absent" if item.found else "no listed runs found"
            return item

        # A packaged stage can have moved with its marker. Only accept a sibling
        # with the original basename and digest when the old file no longer exists.
        stage = marker.with_name(declared.name)
        if declared != stage and (
            declared.parent != marker.parent.parent or os.path.lexists(declared)
        ):
            raise Refused("non-local stage path")
        item.stage = stage
        if not os.path.lexists(stage):
            raise Refused("stage missing")
        source_before = stamp(stage, database=True)
        item.stage_hash = digest(stage)
        if item.stage_hash != sha:
            raise Refused("stage digest differs from marker")
        check_stage(db, formal_tables, item, raw)
        if stamp(stage, database=True) != source_before or stamp(marker) != before:
            raise Refused("stage or marker changed")
        if any(delta for _, delta in item.counts.values()):
            item.category, item.reason = PARTLY, "missing or different rows"
        elif os.path.lexists(marker.with_name(EVIDENCE)):
            raise Refused("evidence already exists")
        else:
            item.category, item.reason = PROVEN, "all stage rows identical"
    except Refused as exc:
        item.reason = str(exc)
    except (OSError, ValueError, sqlite3.Error, RuntimeError, KeyError):
        item.reason = "unreadable marker, database or schema"
    return item


def fail_scan(error: OSError) -> None:
    raise Refused("incomplete directory scan") from error


def discover(scratch: Path) -> list[Path]:
    if scratch.resolve(strict=True) != scratch or not scratch.is_dir():
        raise Refused("unsafe scratch directory")
    markers: list[Path] = []
    for directory, dirs, files in os.walk(scratch, onerror=fail_scan, followlinks=False):
        if PENDING in files or PENDING in dirs:
            markers.append(Path(directory) / PENDING)
    return sorted(markers)


def preview(formal: Path, markers: Sequence[Path]) -> tuple[Stamp, list[Result]]:
    with snapshot(formal) as version, closing(readonly(formal)) as db:
        schema = checked_schema(db, known_schema())
        results: list[Result] = []
        for index, marker in enumerate(markers, 1):
            item = inspect_marker(db, schema, marker)
            results.append(item)
            if index % 25 == 0:
                print(f"Checked {index}/{len(markers)}", file=sys.stderr, flush=True)
    return version, results


def rename_exclusive(directory: int, old: str, new: str) -> None:
    """Atomic no-clobber rename in a pinned directory, even if the destination races us."""
    libc = ctypes.CDLL(None, use_errno=True)
    if sys.platform == "darwin":
        rename, flags = libc.renameatx_np, 4  # RENAME_EXCL
    elif sys.platform.startswith("linux"):
        rename, flags = libc.renameat2, 1  # RENAME_NOREPLACE
    else:
        raise Refused("no exclusive rename available")
    if rename(directory, os.fsencode(old), directory, os.fsencode(new), flags) != 0:
        raise Refused("exclusive rename failed")


@contextmanager
def pinned(folder: Path, scratch: Path) -> Generator[int]:
    if (
        folder == scratch
        or not folder.is_relative_to(scratch)
        or folder.resolve(strict=True) != folder
    ):
        raise Refused("unsafe marker directory")
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if not os.path.samestat(os.fstat(fd), folder.stat()):
            raise Refused("directory changed")
        yield fd
    finally:
        os.close(fd)


def confirm() -> None:
    if not sys.stdin.isatty() or input("Rename listed markers? [y/N] ") != "y":
        raise Refused("terminal confirmation required")


def retire(scratch: Path, formal: Path, version: Stamp, items: list[Result]) -> None:
    candidates = [item for item in items if item.category == PROVEN]
    if not candidates:
        raise Refused("no proven markers")
    confirm()
    with snapshot(formal) as current:
        if current != version:
            raise Refused("formal database changed")
        for item in candidates:
            marker, stage = item.marker, item.stage
            if stage is None or marker.name != PENDING or marker.parent != stage.parent:
                raise Refused("invalid plan")
            with pinned(marker.parent, scratch) as directory:
                before = stamp(stage, database=True)
                original = stamp(marker)
                if digest(stage) != item.stage_hash or digest(marker) != item.marker_hash:
                    raise Refused("stage or marker digest changed")
                if os.path.lexists(marker.with_name(EVIDENCE)):
                    raise Refused("destination occupied")
                proof = {
                    "marker": str(marker),
                    "marker_sha256": item.marker_hash,
                    "stage": str(stage),
                    "stage_sha256": item.stage_hash,
                    "formal": str(formal),
                    "formal_stamp": version._asdict(),
                    "table_rows_and_differences": item.counts,
                    "classification": PROVEN,
                }
                proof_name = f"MERGED_EVIDENCE.{os.urandom(12).hex()}.proof.json"
                flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_NOFOLLOW
                with os.fdopen(os.open(proof_name, flags, 0o600, dir_fd=directory), "w") as out:
                    json.dump(proof, out, sort_keys=True)
                    out.flush()
                    os.fsync(out.fileno())
                created_proof = os.stat(proof_name, dir_fd=directory, follow_symlinks=False)
                try:
                    if (
                        stamp(stage, database=True) != before
                        or stamp(formal, database=True) != version
                        or stamp(marker) != original
                        or not os.path.samestat(os.fstat(directory), marker.parent.stat())
                    ):
                        raise Refused("files changed before rename")
                    rename_exclusive(directory, PENDING, EVIDENCE)
                except BaseException:
                    try:
                        current_proof = os.stat(proof_name, dir_fd=directory, follow_symlinks=False)
                        if os.path.samestat(current_proof, created_proof):
                            os.unlink(proof_name, dir_fd=directory)
                    except FileNotFoundError:
                        pass
                    raise
                print(f"Retired {marker}  proof: {marker.with_name(proof_name)}")


def restore(scratch: Path, proof: Path, *, execute: bool) -> None:
    if not re.fullmatch(r"MERGED_EVIDENCE\.[0-9a-f]{24}\.proof\.json", proof.name):
        raise Refused("expected a retirement proof")
    with pinned(proof.parent, scratch) as directory:
        evidence = proof.with_name(EVIDENCE)
        pending = proof.with_name(PENDING)
        original = stamp(proof)
        before = stamp(evidence)
        if original.size > 65536 or os.path.lexists(pending):
            raise Refused("invalid proof or destination occupied")
        parsed: object = json.loads(proof.read_text(encoding="utf-8"))
        if not isinstance(parsed, dict):
            raise Refused("invalid proof")
        record = cast(dict[str, object], parsed)
        if (
            record.get("classification") != PROVEN
            or record.get("marker") != str(pending)
            or record.get("marker_sha256") != digest(evidence)
        ):
            raise Refused("proof mismatch")
        print(f"Restore {evidence} -> {pending}")
        if execute:
            confirm()
            if (
                stamp(proof) != original
                or stamp(evidence) != before
                or digest(evidence) != record["marker_sha256"]
                or not os.path.samestat(os.fstat(directory), proof.parent.stat())
            ):
                raise Refused("restore inputs changed")
            rename_exclusive(directory, EVIDENCE, PENDING)


def measure(folder: Path) -> tuple[int | None, float]:
    """Latest descendant mtime, private bytes counted once per inode within a folder."""
    latest = folder.lstat().st_mtime
    size: int | None = 0
    seen: set[tuple[int, int]] = set()
    for directory, dirs, files in os.walk(folder, onerror=fail_scan):
        for name in (*dirs, *files):
            file = Path(directory) / name
            info = file.lstat()
            latest = max(latest, info.st_mtime)
            key = info.st_dev, info.st_ino
            if stat.S_ISREG(info.st_mode) and key not in seen:
                seen.add(key)
                try:
                    measured = private_size_for_path(file)
                except OSError:
                    size = None
                else:
                    if size is not None:
                        size += measured
    return size, latest


def total(values: Iterator[int | None]) -> int | None:
    amount = 0
    for value in values:
        if value is None:
            return None
        amount += value
    return amount


def report(
    scratch: Path,
    results: list[Result],
    output: Path,
    now: float,
    measure_folder: Callable[[Path], tuple[int | None, float]] = measure,
) -> None:
    try:
        relative_output = output.relative_to(scratch)
    except ValueError as exc:
        raise Refused("reports must be inside the scratch directory") from exc
    if not relative_output.parts or output.resolve(strict=True) != output:
        raise Refused("unsafe report directory")
    groups: dict[Path, list[Result]] = defaultdict(list)
    for item in results:
        groups[scratch / item.marker.relative_to(scratch).parts[0]].append(item)
    if scratch / relative_output.parts[0] in groups:
        raise Refused("report directory is inside a folder containing markers")
    decisions: list[tuple[int | str, Path, str, str, str, int | None, int | None]] = []
    eligible: list[tuple[Path, int]] = []
    unknown_size: set[Path] = set()
    mixed = 0
    for folder, group in groups.items():
        kinds = {item.category for item in group}
        if len(kinds) > 1:
            mixed += 1
        if ABSENT not in kinds:
            if kinds == {PROVEN}:
                size, _latest = measure_folder(folder)
                if size is None:
                    unknown_size.add(folder)
                else:
                    eligible.append((folder, size))
            continue
        size, latest = measure_folder(folder)
        if size is None:
            unknown_size.add(folder)
        if now - latest > 7 * 86400:
            decisions.append(
                (
                    size if size is not None else "unknown",
                    folder,
                    datetime.fromtimestamp(latest, UTC).isoformat(),
                    " | ".join(sorted(kinds)),
                    " || ".join(sorted({item.statuses for item in group if item.statuses})),
                    total(item.strategies for item in group),
                    total(item.cells for item in group),
                )
            )
    with (output / "markers.csv").open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            (
                "marker",
                "classification",
                "reason",
                "run_count",
                "runs_in_formal",
                "stage",
                "marker_sha256",
                "stage_sha256",
                "table_rows_and_differences",
                "marker_status",
                "strategies",
                "cells",
            )
        )
        for item in results:
            writer.writerow(
                (
                    item.marker,
                    item.category,
                    item.reason,
                    item.runs,
                    item.found,
                    item.stage,
                    item.marker_hash,
                    item.stage_hash,
                    json.dumps(item.counts, sort_keys=True),
                    item.statuses,
                    item.strategies,
                    item.cells,
                )
            )
    with (output / "owner-decision.csv").open("x", encoding="utf-8-sig", newline="") as stream:
        writer = csv.writer(stream)
        writer.writerow(
            (
                "path",
                "private_bytes",
                "last_modified_utc",
                "classifications",
                "marker_status",
                "strategies",
                "cells",
            )
        )
        for size, folder, *other in sorted(decisions, reverse=True):
            writer.writerow((folder, size, *other))
    counts = Counter(item.category for item in results)
    command = shlex.join(
        [str(scratch.parent.parent / ".venv/bin/python"), "-B", str(Path(__file__).resolve())]
    )
    candidates = sum(item.runs > 0 and item.runs == item.found for item in results)
    compared = sum(bool(item.counts) for item in results)
    private = sum(size for _, size in eligible)
    lines = [
        "# 已入庫標記清除工具唯讀預覽",
        "",
        f"共 {len(groups)} 個頂層資料夾、{len(results)} 個標記。混合分類 {mixed} 個資料夾。",
        f"run 全在 {candidates} 個。完成逐表比對 {compared} 個。見 markers.csv。",
        "",
        *(f"- {key} {counts[key]}" for key in (PROVEN, PARTLY, ABSENT, UNKNOWN)),
        "",
        f"全部標記均已證明且私有大小可量測的資料夾 {len(eligible)} 個。"
        f"以上資料夾已量測私有大小合計 {private:,} bytes "
        f" ({private / 2**30:.3f} GiB)。這是可解除標記的上限。其他刪除條件仍須另查。",
        f"另有 {len(unknown_size)} 個資料夾私有大小未知, "
        "未列入可解除標記清單或已量測合計。",
        "改名不回收空間。此預覽未改名。",
        "",
        f"owner-decision.csv 列出含 NOT_IN_FORMAL 標記且最後異動超過 7 天的 "
        f"{len(decisions)} 個資料夾。private_bytes 欄位的 unknown 表示無法量測; "
        "策略和格數空白表示未知。",
        "",
        "## Owner 終端機操作",
        "",
        "重新預覽當時的全部標記。核對清單後輸入 y。只有當次證明成功者才會改名。",
        "",
        "```bash",
        command + " --execute",
        "```",
        "",
        "還原時將下方路徑換成改名時列印的 proof 檔。省略 --execute 可預覽。",
        "",
        "```bash",
        command + " restore '/path/to/MERGED_EVIDENCE.<id>.proof.json' --execute",
        "```",
        "",
        "## 全部標記均已證明的資料夾",
        "",
        *(f"- {folder} ({size:,} bytes)" for folder, size in eligible),
        "",
        "## 私有大小未知 (未列入可解除標記清單)",
        "",
        *(f"- {folder}" for folder in sorted(unknown_size)),
    ]
    with (output / "summary.md").open("x", encoding="utf-8") as stream:
        stream.write("\n".join(lines) + "\n")


def main(argv: Sequence[str] | None = None) -> int:
    version_status = check_official_tool_version(
        "msa_merge_marker_retire", argv, tool_path=Path(__file__)
    )
    if version_status:
        return version_status
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--execute", action="store_true")
    parser.add_argument("--report-dir", type=Path, help="new report files in a scratch folder")
    restore_parser = parser.add_subparsers(dest="operation").add_parser(
        "restore", allow_abbrev=False
    )
    restore_parser.add_argument("proof", type=Path)
    restore_parser.add_argument("--execute", action="store_true", default=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    try:
        root = canonical_project_root()
        scratch = root / ".task-data/_scratch"
        if args.execute and check_main_freshness("msa_merge_marker_retire", ["--execute"]):
            return 2
        if args.operation == "restore":
            ensure_idle()
            restore(scratch, args.proof, execute=args.execute)
            return 0
        from lottolab.infrastructure.persistence.project_database_paths import (
            project_database_environment,
        )

        formal = Path(project_database_environment({})["LOTTOLAB_REPLAY_BACKFILL_DB"])
        markers = discover(scratch)
        version, results = preview(formal, markers)
        for item in results:
            print(item.category, item.marker, item.reason, f"{item.found}/{item.runs}")
        print(f"Total {len(results)}", dict(Counter(item.category for item in results)))
        if args.report_dir:
            report(scratch, results, args.report_dir, time.time())
        if args.execute:
            retire(scratch, formal, version, results)
    except Refused as exc:
        print(str(exc), file=sys.stderr)
        return 2
    except (OSError, sqlite3.Error, ValueError, KeyError, RuntimeError, EOFError):
        print("Cannot verify inputs or complete operation. Check paths and locks.", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
