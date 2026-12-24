#!/usr/bin/env python3
"""Create and verify endpoint-limited replay draw databases."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sqlite3
import stat
import sys
import tempfile
from datetime import date
from pathlib import Path
from typing import Any, cast

from lottolab.application.holdout.promotion import (
    DrawReadMode,
    draw_exclusion_clause,
    draw_upper_bound,
)
from lottolab.application.holdout.read_guard import guard_draw_read
from lottolab.domain.draws import LotteryType
from lottolab.infrastructure.imports.csv_draws import normalized_draw_record_hash
from lottolab.infrastructure.persistence.draw_schema import (
    LocalDataError,
    LocalDataPaths,
    SchemaMigrationError,
    initialize_schema,
    open_database,
)

ROOT = Path(__file__).resolve().parents[1]
MAIN_CHECKOUT = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
SCRATCH = MAIN_CHECKOUT / ".task-data" / "_scratch"
FORMAL_DATABASE = MAIN_CHECKOUT / "data" / "databases" / "lottolab.db"
ENTRY_POINT = "tools/msa_replay_source.py"
# Written by make beside the database; an unchanged hash proves the file is still
# the endpoint-limited output, so nothing past the endpoint has to be queried.
MANIFEST_NAME = "source-manifest.json"
LOTTERIES = ("BIG_LOTTO", "DAILY_539", "POWER_LOTTO")
COPY_COLUMNS = (
    "draw_number", "draw_date", "main_numbers_json", "special_numbers_json",
    "normalized_record_hash", "source_name", "source_reference", "created_at", "updated_at",
)


class ReplaySourceError(ValueError):
    """Input or destination is unsafe for replay source creation."""


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _safe_root(path: Path) -> Path:
    resolved = path.expanduser().absolute()
    scratch = SCRATCH.resolve()
    if not resolved.is_relative_to(SCRATCH) or resolved == SCRATCH:
        raise ReplaySourceError(f"output root must be under {SCRATCH}")
    if any(part.casefold() == "lotterynew" for part in resolved.parts):
        raise ReplaySourceError("LotteryNew output paths are forbidden")
    if resolved.is_symlink():
        raise ReplaySourceError("output root must not be a symbolic link")
    if not resolved.resolve().is_relative_to(scratch):
        raise ReplaySourceError("output root must not traverse a symbolic link outside scratch")
    return resolved


def _source_database(path: Path) -> Path:
    candidate = path.expanduser().absolute()
    if candidate.is_symlink():
        raise ReplaySourceError("source database must not be a symbolic link")
    if not candidate.is_file():
        raise ReplaySourceError(f"source database does not exist: {candidate}")
    if Path(str(candidate) + "-wal").exists() or Path(str(candidate) + "-journal").exists():
        raise ReplaySourceError("source database has active SQLite sidecars; stop its writer first")
    return candidate


def select_scoped_rows(database: Path, lottery: str) -> list[sqlite3.Row]:
    upper = draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
    excluded, params = draw_exclusion_clause(lottery, DrawReadMode.EXPERIMENT)
    if upper is None:
        raise ReplaySourceError(f"selection endpoint is not configured for {lottery}")
    with open_database(LocalDataPaths(database.parent, database), read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        try:
            duplicates = conn.execute(
                "SELECT COUNT(*) FROM (SELECT draw_number FROM draws WHERE lottery_type=? "
                "AND CAST(draw_number AS INTEGER)<=? "
                "GROUP BY CAST(draw_number AS INTEGER) HAVING COUNT(*)>1)", (lottery, upper),
            ).fetchone()[0]
            if duplicates:
                raise ReplaySourceError(f"duplicate draw IDs found for {lottery}: {duplicates}")
            rows = conn.execute(
                "SELECT " + ",".join(COPY_COLUMNS) + " FROM draws WHERE lottery_type=? "
                "AND CAST(draw_number AS INTEGER)<=?" + excluded +
                " ORDER BY CAST(draw_number AS INTEGER)",
                (lottery, upper, *params),
            ).fetchall()
        except sqlite3.OperationalError as exc:
            raise ReplaySourceError("source schema is missing required draw columns") from exc
        guard_draw_read(lottery, [row["draw_number"] for row in rows], entry_point=ENTRY_POINT)
        return rows


def _build(source: Path, destination: Path, lotteries: tuple[str, ...]) -> tuple[int, str]:
    destination.mkdir(mode=0o700, parents=True)
    os.chmod(destination, 0o700)
    db = destination / "lottolab.db"
    initialize_schema(LocalDataPaths(destination, db))
    all_counts = 0
    with open_database(LocalDataPaths(destination, db), read_only=False) as target:
        target.execute("BEGIN IMMEDIATE")
        for lottery in lotteries:
            rows = select_scoped_rows(source, lottery)
            if not rows:
                raise ReplaySourceError(f"no eligible draws found for {lottery}")
            run_id = f"replay-source-{lottery.lower()}"
            target.execute(
                "INSERT INTO ingestion_runs (id,operation_type,status,lottery_type,source_filename,"
                "source_sha256,parser_version,total_count,inserted_count,skipped_count,conflict_count,"
                "failed_count,first_draw_number,last_draw_number,started_at,completed_at,error_summary)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,NULL)",
                (run_id,"ENDPOINT_LIMITED_REPLAY_SOURCE","COMPLETED",lottery,source.name,
                 _sha256(source),"msa-replay-source-v1",len(rows),len(rows),0,0,0,
                 rows[0]["draw_number"],rows[-1]["draw_number"],"2026-12-24T00:00:00+00:00",
                 "2026-12-24T00:00:00+00:00"),
            )
            fields = ",".join(COPY_COLUMNS)
            placeholders = ",".join("?" for _ in COPY_COLUMNS)
            for row in rows:
                target.execute(
                    f"INSERT INTO draws (lottery_type,{fields},ingestion_run_id) "
                    f"VALUES (?,{placeholders},?)",
                    (lottery, *(row[column] for column in COPY_COLUMNS), run_id),
                )
            all_counts += len(rows)
        target.commit()
    os.chmod(db, 0o600)
    digest = _sha256(db)
    manifest = destination / MANIFEST_NAME
    manifest.write_text(
        json.dumps({"database_sha256": digest, "lotteries": list(lotteries)}), encoding="utf-8"
    )
    os.chmod(manifest, 0o600)
    return all_counts, digest


def _manifest(database: Path) -> dict[str, Any] | None:
    """Return the make manifest of an unchanged output, or ``None`` if there is none."""

    path = database.parent / MANIFEST_NAME
    if not path.is_file():
        return None
    loaded: object = json.loads(path.read_text(encoding="utf-8"))
    manifest = cast(dict[str, Any], loaded if isinstance(loaded, dict) else {})
    if manifest.get("database_sha256") != _sha256(database):
        raise ReplaySourceError("database changed since make; create a fresh source with make")
    return manifest


def make(source: Path, output_root: Path, lotteries: tuple[str, ...]) -> int:
    source = _source_database(source)
    root = _safe_root(output_root)
    output_db = root / "selection" / "lottolab.db"
    if root.exists() and output_db.is_file():
        manifest = _manifest(output_db)
        different = manifest is None or manifest.get("lotteries") != list(lotteries)
        total = 0
        for lottery in () if different else lotteries:
            existing = [tuple(row) for row in select_scoped_rows(output_db, lottery)]
            if existing != [tuple(row) for row in select_scoped_rows(source, lottery)]:
                different = True
            total += len(existing)
        if different:
            raise ReplaySourceError(
                "output root already exists with different content; refusing overwrite"
            )
        print(f"verified existing source: rows={total} sha256={_sha256(output_db)}")
    else:
        if root.exists() and any(item.name != "progress.md" for item in root.iterdir()):
            raise ReplaySourceError(
                "output root already exists but has no complete selection/lottolab.db"
            )
        root.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        staging = Path(tempfile.mkdtemp(prefix=".msa-replay-source-", dir=root.parent))
        try:
            total, digest = _build(source, staging / "selection", lotteries)
            if root.exists():
                os.replace(staging / "selection", output_db.parent)
                staging.rmdir()
            else:
                os.replace(staging, root)
        except Exception:
            shutil.rmtree(staging, ignore_errors=True)
            raise
        print(f"created source: rows={total} sha256={digest}")
    print(f"--source-database {output_db}")
    return 0


def verify(database: Path) -> int:
    db = database.expanduser().absolute()
    if db.name != "lottolab.db":
        raise ReplaySourceError("database filename must be lottolab.db")
    if db.is_symlink():
        raise ReplaySourceError("database is a symbolic link; use a regular private file")
    if not db.is_file():
        raise ReplaySourceError(f"database does not exist: {db}")
    if stat.S_IMODE(db.parent.stat().st_mode) != 0o700:
        raise ReplaySourceError("database directory mode must be 0700; chmod 0700 <directory>")
    if stat.S_IMODE(db.stat().st_mode) != 0o600:
        raise ReplaySourceError("database mode must be 0600; chmod 0600 <database>")
    if db.stat().st_nlink != 1:
        raise ReplaySourceError("database has multiple hard links; create a fresh source with make")
    if Path(str(db) + "-wal").exists() or Path(str(db) + "-journal").exists():
        raise ReplaySourceError("database is being written; stop the writer and retry")
    db.resolve(strict=True)
    if any(part.casefold() == ".git" for part in db.parts):
        raise ReplaySourceError(
            "database is inside a Git worktree; move it under .task-data/_scratch"
        )
    post_endpoint = "UNKNOWN" if _manifest(db) is None else "0"
    counts: list[tuple[str, int, int]] = []
    with open_database(LocalDataPaths(db.parent, db), read_only=True) as conn:
        conn.row_factory = sqlite3.Row
        for lottery in LOTTERIES:
            upper = draw_upper_bound(lottery, DrawReadMode.EXPERIMENT)
            excluded, params = draw_exclusion_clause(lottery, DrawReadMode.EXPERIMENT)
            assert upper is not None
            rows = conn.execute(
                "SELECT draw_number,draw_date,main_numbers_json,special_numbers_json,"
                "normalized_record_hash FROM draws WHERE lottery_type=? "
                "AND CAST(draw_number AS INTEGER)<=?"
                + excluded
                + " ORDER BY CAST(draw_number AS INTEGER)",
                (lottery, upper, *params),
            ).fetchall()
            guard_draw_read(lottery, [row[0] for row in rows], entry_point=ENTRY_POINT)
            if len({int(row[0]) for row in rows}) != len(rows):
                raise ReplaySourceError(f"duplicate draw IDs found for {lottery}")
            for row in rows:
                try:
                    actual_hash = normalized_draw_record_hash(
                        lottery_type=LotteryType(lottery),
                        draw_number=str(row[0]),
                        draw_date_value=date.fromisoformat(str(row[1])),
                        main_numbers=tuple(json.loads(str(row[2]))),
                        special_numbers=tuple(json.loads(str(row[3]))),
                    )
                except (TypeError, ValueError, json.JSONDecodeError) as exc:
                    raise ReplaySourceError(f"draw content is invalid for {lottery}") from exc
                if actual_hash != row[4]:
                    raise ReplaySourceError(f"normalized record hash mismatch for {lottery}")
            counts.append((lottery, len(rows), int(rows[-1][0]) if rows else 0))
    for lottery, count, maximum in counts:
        print(f"{lottery}: rows={count} max_draw={maximum} post_endpoint={post_endpoint}")
    print(f"sha256={_sha256(db)}")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    maker = sub.add_parser("make", help="build an endpoint-limited source under scratch")
    maker.add_argument("--source", type=Path, default=FORMAL_DATABASE)
    maker.add_argument("--output-root", type=Path, required=True)
    maker.add_argument("--lottery", choices=LOTTERIES, action="append")
    checker = sub.add_parser("verify", help="check a replay source's safety and endpoint")
    checker.add_argument("database", type=Path)
    args = parser.parse_args(argv)
    try:
        if args.command == "make":
            return make(args.source, args.output_root, tuple(args.lottery or LOTTERIES))
        return verify(args.database)
    except (
        OSError, sqlite3.Error, LocalDataError, SchemaMigrationError, ReplaySourceError, ValueError
    ) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
