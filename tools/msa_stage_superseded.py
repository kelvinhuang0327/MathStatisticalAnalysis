#!/usr/bin/env python3
"""Prove every in-range stage cell, payload, and ordered ticket survives elsewhere.

Payloads are compared without printing their contents. Cells past the configured
draw endpoints are refused before their payloads are read. A proof is never a
deletion command.

Dataset, lottery, strategy, draw, date, status, retry count and tickets must match.
Cells with the same cell_identity need byte-identical payload_json and the same
result_identity. Cells with a different cell_identity may differ only in the keys
cell_identity, result_identity, execution_version and engine_version. Only a full
proof from the current version lets msa_delete.py preview the old stage.
"""

from __future__ import annotations

import argparse
import fcntl
import hashlib
import json
import os
import re
import sqlite3
import sys
import tempfile
from collections import Counter
from collections.abc import Callable
from contextlib import ExitStack, closing
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

VERSION = 2
IDENTITY_PAYLOAD_KEYS = frozenset(
    {"cell_identity", "result_identity", "execution_version", "engine_version"}
)
MAX_AUTHORIZED_DRAW_ID = {
    "BIG_LOTTO": 115000011,
    "DAILY_539": 115000102,
    "POWER_LOTTO": 114000065,
}
MAIN = Path("/Users/kelvin/VibeCoding-WorkSpace/MathStatisticalAnalysis")
SCRATCH = MAIN / ".task-data/_scratch"
FORMAL = MAIN / "data/databases/replay-backfill.sqlite3"
AUDIT = SCRATCH / "merge_pending_audit/superseded_verified.json"


def _snapshot(path: Path) -> tuple[int, int, int, int, int]:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"not a regular file: {path}")
    s = path.stat()
    return (s.st_dev, s.st_ino, s.st_size, s.st_mtime_ns, s.st_ctime_ns)


def _sidecars(path: Path) -> tuple[tuple[int, int, int, int, int] | None, ...]:
    found: list[tuple[int, int, int, int, int] | None] = []
    for suffix in ("-wal", "-journal"):
        p = Path(str(path) + suffix)
        if p.exists():
            found.append(_snapshot(p))
        else:
            found.append(None)
    return tuple(found)


def file_hash(path: Path) -> str:
    before = _snapshot(path)
    if any(s is not None and s[2] > 0 for s in _sidecars(path)):
        raise ValueError(f"active SQLite sidecar: {path}")
    digest = hashlib.sha256()
    with path.open("rb") as stream:
        for chunk in iter(lambda: stream.read(4 * 1024 * 1024), b""):
            digest.update(chunk)
    if before != _snapshot(path) or any(s is not None and s[2] > 0 for s in _sidecars(path)):
        raise ValueError(f"file changed during hashing: {path}")
    return digest.hexdigest()


def _connect(path: Path) -> sqlite3.Connection:
    con = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    con.execute("PRAGMA query_only=ON")
    con.execute("BEGIN")
    return con


def _ticket_numbers(value: str) -> tuple[int, ...]:
    parsed: object = json.loads(value)
    if not isinstance(parsed, list):
        raise ValueError("ticket numbers must be an array")
    numbers = cast(list[object], parsed)
    if any(type(number) is not int for number in numbers):
        raise ValueError("ticket numbers must be integers")
    return tuple(cast(list[int], numbers))


def _tickets(
    con: sqlite3.Connection, identity: str
) -> tuple[tuple[int, tuple[int, ...], tuple[int, ...]], ...]:
    rows = con.execute(
        "SELECT ticket_position, main_numbers_json, special_numbers_json "
        "FROM replay_backfill_tickets WHERE cell_identity=? ORDER BY ticket_position",
        (identity,),
    )
    return tuple(
        (pos, _ticket_numbers(main), _ticket_numbers(special)) for pos, main, special in rows
    )


@dataclass(frozen=True)
class Comparison:
    total: int
    covered: int
    execution_version_different: int
    missing: dict[str, int]
    used: tuple[str, ...]
    same_identity_payload_bytes: int
    changed_identity_payload_equivalent: int


def _payload_without_identity(value: str) -> str:
    parsed = json.loads(
        value, parse_constant=lambda item: (_ for _ in ()).throw(ValueError(item))
    )
    parsed = json.loads(json.dumps(parsed))
    if not isinstance(parsed, dict):
        raise ValueError("payload_json must be an object")
    result = cast(dict[str, Any], parsed).copy()
    for key in IDENTITY_PAYLOAD_KEYS:
        result.pop(key, None)
    return json.dumps(result, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def compare(old: Path, replacements: list[Path]) -> Comparison:
    """Compare all rows, never selecting outcome columns or printing draw IDs."""
    if not replacements:
        raise ValueError("at least one replacement is required")
    paths = [old, *replacements]
    if len({p.resolve() for p in paths}) != len(paths):
        raise ValueError("duplicate or self replacement")
    before = {p: (_snapshot(p), _sidecars(p)) for p in paths}
    if any(any(s is not None and s[2] > 0 for s in side) for _, side in before.values()):
        raise ValueError("SQLite sidecar exists; database must first be checkpointed")
    missing: Counter[str] = Counter()
    total = covered = different = same_identity = equivalent_identity = 0
    used: set[str] = set()
    with ExitStack() as stack:
        source = stack.enter_context(closing(_connect(old)))
        destinations = [(p, stack.enter_context(closing(_connect(p)))) for p in replacements]
        for lottery, draw in source.execute(
            "SELECT lottery_type,target_draw_id FROM replay_backfill_cells"
        ):
            if (
                lottery not in MAX_AUTHORIZED_DRAW_ID
                or int(str(draw)) > MAX_AUTHORIZED_DRAW_ID[lottery]
            ):
                raise ValueError("cell exceeds the authorized draw endpoint")
        cells = source.execute(
            "SELECT cell_identity,lottery_type,strategy_id,strategy_version,execution_version,"
            "dataset_identity,target_draw_id,target_draw_date,execution_status,result_identity,"
            "attempts,payload_json "
            "FROM replay_backfill_cells"
        )
        for (
            identity,
            lottery,
            strategy,
            version,
            execution,
            dataset,
            draw,
            date,
            state,
            result_identity,
            attempts,
            payload,
        ) in cells:
            total += 1
            expected = _tickets(source, identity)
            found = False
            same_identity_seen = False
            for dest_path, con in destinations:
                same_id = con.execute(
                    "SELECT lottery_type,strategy_id,strategy_version,execution_version,"
                    "dataset_identity,target_draw_id,target_draw_date,execution_status,"
                    "result_identity,attempts "
                    "FROM replay_backfill_cells WHERE cell_identity=?",
                    (identity,),
                ).fetchone()
                if same_id is None:
                    continue
                same_identity_seen = True
                (
                    candidate_lottery, candidate_strategy, candidate_version,
                    candidate_execution, candidate_dataset, candidate_draw, candidate_date,
                    candidate_state, candidate_result, candidate_attempts,
                ) = same_id
                if (
                    candidate_lottery not in MAX_AUTHORIZED_DRAW_ID
                    or int(str(candidate_draw)) > MAX_AUTHORIZED_DRAW_ID[candidate_lottery]
                ):
                    continue
                candidate_payload_row = con.execute(
                    "SELECT payload_json FROM replay_backfill_cells WHERE cell_identity=?",
                    (identity,),
                ).fetchone()
                if candidate_payload_row is None:
                    continue
                if (
                    candidate_lottery == lottery
                    and candidate_strategy == strategy
                    and candidate_version == version
                    and candidate_dataset == dataset
                    and candidate_draw == draw
                    and candidate_date == date
                    and candidate_state == state
                    and candidate_result == result_identity
                    and candidate_attempts == attempts
                    and candidate_payload_row[0] == payload
                    and _tickets(con, identity) == expected
                ):
                    covered += 1
                    different += int(candidate_execution != execution)
                    same_identity += 1
                    used.add(str(dest_path))
                    found = True
                    break
            if same_identity_seen:
                if not found:
                    missing[f"{lottery}/{strategy}/{version}"] += 1
                continue
            for dest_path, con in destinations:
                # Scan both date partitions, then compare the date as data.
                for same_date in (True, False):
                    op = "=" if same_date else "<>"
                    rows = con.execute(
                        "SELECT cell_identity,execution_version,execution_status,dataset_identity,"
                        "target_draw_date,attempts,payload_json "
                        "FROM replay_backfill_cells WHERE lottery_type=? AND strategy_id=? "
                        "AND target_draw_date " + op + " ? AND target_draw_id=? "
                        "AND strategy_version=?",
                        (lottery, strategy, date, draw, version),
                    )
                    for (
                        candidate_id,
                        candidate_execution,
                        candidate_state,
                        candidate_dataset,
                        candidate_date,
                        candidate_attempts,
                        candidate_payload,
                    ) in rows:
                        equivalent_payload = (
                            candidate_id != identity
                            and _payload_without_identity(candidate_payload)
                            == _payload_without_identity(payload)
                        )
                        if (
                            candidate_state == state
                            and candidate_dataset == dataset
                            and candidate_date == date
                            and candidate_attempts == attempts
                            and equivalent_payload
                            and _tickets(con, candidate_id) == expected
                        ):
                            covered += 1
                            different += int(candidate_execution != execution)
                            equivalent_identity += int(equivalent_payload)
                            used.add(str(dest_path))
                            found = True
                            break
                    if found:
                        break
                if found:
                    break
            if not found:
                missing[f"{lottery}/{strategy}/{version}"] += 1
    for p in paths:
        if before[p] != (_snapshot(p), _sidecars(p)):
            raise ValueError(f"file changed during comparison: {p}")
    return Comparison(
        total, covered, different, dict(sorted(missing.items())), tuple(sorted(used)),
        same_identity, equivalent_identity
    )


def _read_audit(path: Path) -> dict[str, Any]:
    if path.is_symlink():
        raise ValueError("audit must not be a symlink")
    if not path.exists():
        return {"format_version": VERSION, "entries": []}
    raw = json.loads(
        path.read_text(encoding="utf-8"),
        parse_constant=lambda x: (_ for _ in ()).throw(ValueError(x)),
    )
    raw = json.loads(json.dumps(raw))
    if not isinstance(raw, dict):
        raise ValueError("invalid superseded audit")
    payload = cast(dict[str, Any], raw)
    if (
        type(payload.get("format_version")) is int
        and payload.get("format_version") == 1
        and isinstance(payload.get("entries"), list)
    ):
        return {"format_version": VERSION, "entries": []}
    if (
        type(payload.get("format_version")) is not int
        or payload.get("format_version") != VERSION
        or not isinstance(payload.get("entries"), list)
    ):
        raise ValueError("invalid superseded audit")
    return payload


def _assert_acyclic(entries: list[dict[str, Any]]) -> None:
    graph: dict[str, list[str]] = {}
    for entry in entries:
        stage = entry.get("stage_db")
        replacements = entry.get("replacements")
        if (
            not isinstance(stage, str)
            or not Path(stage).is_absolute()
            or str(Path(stage).resolve()) != stage
            or stage in graph
        ):
            raise ValueError("invalid proof stage")
        if not isinstance(replacements, list) or not replacements:
            raise ValueError("invalid proof replacements")
        destinations: list[str] = []
        for raw in cast(list[Any], replacements):
            if not isinstance(raw, dict):
                raise ValueError("invalid proof replacement")
            replacement = cast(dict[str, Any], raw)
            destination = replacement.get("path")
            if (
                not isinstance(destination, str)
                or not Path(destination).is_absolute()
                or str(Path(destination).resolve()) != destination
            ):
                raise ValueError("invalid proof replacement path")
            destinations.append(destination)
        graph[stage] = destinations
    active: set[str] = set()
    complete: set[str] = set()

    def visit(stage: str) -> None:
        if stage in active:
            raise ValueError("circular supersession")
        if stage in complete or stage not in graph:
            return
        active.add(stage)
        for destination in graph[stage]:
            visit(destination)
        active.remove(stage)
        complete.add(stage)

    for stage in graph:
        visit(stage)


def approved(
    target: Path,
    marker: Path,
    marker_db: Path,
    marker_hash: str,
    audit: Path,
    formal: Path,
    batch: list[Path],
    hash_file: Callable[[Path], str],
) -> bool:
    """Check a proof at deletion time, including all its live dependencies."""
    try:
        entries = cast(list[Any], _read_audit(audit)["entries"])
        if any(not isinstance(item, dict) for item in entries):
            return False
        _assert_acyclic(cast(list[dict[str, Any]], entries))
        by_stage: dict[str, dict[str, Any]] = {}
        for raw_entry in entries:
            if not isinstance(raw_entry, dict):
                return False
            entry = cast(dict[str, Any], raw_entry)
            stage = entry.get("stage_db")
            replacements = entry.get("replacements")
            if (
                not isinstance(stage, str)
                or not Path(stage).is_absolute()
                or stage in by_stage
                or not isinstance(replacements, list)
                or not replacements
            ):
                return False
            by_stage[stage] = entry
            for raw_replacement in cast(list[Any], replacements):
                if not isinstance(raw_replacement, dict):
                    return False
                replacement = cast(dict[str, Any], raw_replacement)
                if (
                    not isinstance(replacement.get("path"), str)
                    or not Path(replacement["path"]).is_absolute()
                ):
                    return False

        # Any cycle in the proof graph makes the audit unusable.
        visiting: set[str] = set()
        visited: set[str] = set()

        def acyclic(stage: str) -> bool:
            if stage in visiting:
                return False
            if stage in visited or stage not in by_stage:
                return True
            visiting.add(stage)
            for item in by_stage[stage]["replacements"]:
                if not acyclic(item["path"]):
                    return False
            visiting.remove(stage)
            visited.add(stage)
            return True

        if not all(acyclic(stage) for stage in by_stage):
            return False
        entry = by_stage.get(str(target))
        if entry is None or target.is_symlink() or not target.is_file():
            return False
        if (
            entry.get("merge_pending_json") != str(marker)
            or entry.get("marker_db") != str(marker_db)
            or entry.get("marker_db_sha256") != marker_hash
            or type(entry.get("total_cells")) is not int
            or entry["total_cells"] <= 0
            or type(entry.get("covered_cells")) is not int
            or entry["covered_cells"] != entry["total_cells"]
            or type(entry.get("execution_version_different")) is not int
            or not 0 <= entry["execution_version_different"] <= entry["total_cells"]
            or type(entry.get("tool_version")) is not int
            or entry.get("tool_version") != VERSION
            or type(entry.get("proof_version")) is not int
            or entry.get("proof_version") != VERSION
            or type(entry.get("same_identity_payload_bytes")) is not int
            or not 0 <= entry["same_identity_payload_bytes"] <= entry["total_cells"]
            or type(entry.get("changed_identity_payload_equivalent")) is not int
            or not 0 <= entry["changed_identity_payload_equivalent"] <= entry["total_cells"]
            or entry["same_identity_payload_bytes"] + entry["changed_identity_payload_equivalent"]
            != entry["total_cells"]
            or not isinstance(entry.get("verified_at"), str)
        ):
            return False
        timestamp = datetime.fromisoformat(entry["verified_at"])
        if timestamp.tzinfo is None:
            return False
        stage_hash = entry.get("stage_sha256")
        if not isinstance(stage_hash, str) or not re.fullmatch("[0-9a-f]{64}", stage_hash):
            return False
        if hash_file(target) != stage_hash:
            return False
        replacement_paths: list[Path] = []
        for item in entry["replacements"]:
            p = Path(item["path"])
            if p.is_symlink() or not p.is_file() or p == target or p in replacement_paths:
                return False
            p_resolved = p.resolve()
            if any(
                p_resolved == b.resolve()
                or b.resolve() in p_resolved.parents
                or p_resolved in b.resolve().parents
                for b in batch
            ):
                return False
            if p == formal:
                if item.get("sha256") is not None:
                    return False
            else:
                digest = item.get("sha256")
                if (
                    not isinstance(digest, str)
                    or not re.fullmatch("[0-9a-f]{64}", digest)
                    or hash_file(p) != digest
                ):
                    return False
            replacement_paths.append(p)
        if formal in replacement_paths:
            proof = compare(target, replacement_paths)
            if proof.total != entry["total_cells"] or proof.covered != proof.total:
                return False
        return True
    except (OSError, ValueError, TypeError, KeyError, sqlite3.Error, RecursionError):
        return False


def _marker(old: Path, scratch: Path) -> Path:
    for directory in (old.parent, *old.parents):
        if directory == scratch or scratch in directory.parents:
            marker = directory / "MERGE_PENDING.json"
            if marker.is_file() and not marker.is_symlink():
                return marker
    raise ValueError("no MERGE_PENDING.json protects the stage")


def verify(
    old: Path,
    replacements: list[Path],
    *,
    scratch: Path = SCRATCH,
    formal: Path = FORMAL,
    audit: Path = AUDIT,
) -> Comparison:
    old = old.resolve(strict=True)
    replacements = [p.resolve(strict=True) for p in replacements]
    scratch = scratch.resolve(strict=True)
    if scratch not in old.parents:
        raise ValueError("old stage must be within scratch")
    marker = _marker(old, scratch)
    marker_before = _snapshot(marker)
    marker_obj = json.loads(
        marker.read_text(encoding="utf-8"),
        parse_constant=lambda value: (_ for _ in ()).throw(ValueError(value)),
    )
    marker_obj = json.loads(json.dumps(marker_obj))
    if not isinstance(marker_obj, dict):
        raise ValueError("invalid marker")
    marker_obj = cast(dict[str, Any], marker_obj)
    if not isinstance(marker_obj.get("db_path"), str) or not isinstance(
        marker_obj.get("db_sha256"), str
    ):
        raise ValueError("invalid marker")
    marker_db = Path(marker_obj["db_path"])
    if not marker_db.is_absolute() or file_hash(marker_db) != marker_obj["db_sha256"]:
        raise ValueError("marker database missing or hash mismatch")
    hashes = {str(p): file_hash(p) for p in [old, *replacements] if p != formal}
    result = compare(old, replacements)
    if not result.total or result.total != result.covered:
        return result
    if marker_before != _snapshot(marker) or any(
        file_hash(Path(p)) != h for p, h in hashes.items()
    ):
        raise ValueError("input changed during verification")
    if marker_db != old and file_hash(marker_db) != marker_obj["db_sha256"]:
        raise ValueError("marker database changed during verification")
    audit.parent.mkdir(parents=True, exist_ok=True)
    if audit.parent.is_symlink() or audit.is_symlink():
        raise ValueError("audit path must not be a symlink")
    lock_path = audit.with_suffix(".lock")
    lock_fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    with os.fdopen(lock_fd, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        payload = _read_audit(audit)
        raw_entries = cast(list[Any], payload["entries"])
        if any(not isinstance(item, dict) for item in raw_entries):
            raise ValueError("invalid proof entry")
        entries = cast(list[dict[str, Any]], raw_entries)
        _assert_acyclic(entries)
        # Refuse a direct two-way dependency, even if the other proof is stale.
        for entry in entries:
            entry_stage = entry.get("stage_db")
            if (
                isinstance(entry_stage, str)
                and entry_stage in map(str, replacements)
                and any(
                    isinstance(item, dict) and cast(dict[str, Any], item).get("path") == str(old)
                    for item in cast(list[Any], entry.get("replacements", []))
                )
            ):
                raise ValueError("circular supersession")
        entry: dict[str, Any] = {
            "stage_db": str(old),
            "stage_sha256": hashes[str(old)],
            "merge_pending_json": str(marker),
            "marker_db": str(marker_db),
            "marker_db_sha256": marker_obj["db_sha256"],
            "total_cells": result.total,
            "covered_cells": result.covered,
            "execution_version_different": result.execution_version_different,
            "proof_version": VERSION,
            "same_identity_payload_bytes": result.same_identity_payload_bytes,
            "changed_identity_payload_equivalent": result.changed_identity_payload_equivalent,
            "tool_version": VERSION,
            "verified_at": datetime.now(UTC).isoformat(),
            "replacements": [
                {"path": str(p), "sha256": None if p == formal else hashes[str(p)]}
                for p in replacements
            ],
        }
        payload["entries"] = [e for e in entries if e.get("stage_db") != str(old)] + [entry]
        _assert_acyclic(payload["entries"])
        serialized = (
            json.dumps(json.loads(json.dumps(payload)), ensure_ascii=False, indent=2) + "\n"
        )
        fd, temp_name = tempfile.mkstemp(prefix=".superseded-", dir=audit.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(serialized)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp_name, audit)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)
    return result


def withdraw_proof(
    stage: Path, replacement: Path, *, audit: Path = AUDIT, formal: Path = FORMAL
) -> None:
    """Withdraw only the matching single-source proof; preserve every other entry."""
    stage = stage.resolve(strict=True)
    replacement = replacement.resolve(strict=True)
    if replacement == formal.resolve():
        raise ValueError("single-source withdrawal does not hash the formal database")
    replacement_hash = file_hash(replacement)
    stage_hash = file_hash(stage)
    if audit.parent.is_symlink() or audit.is_symlink():
        raise ValueError("audit path must not be a symlink")
    lock_fd = os.open(audit.with_suffix(".lock"), os.O_RDWR | os.O_NOFOLLOW)
    with os.fdopen(lock_fd, "a+") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        payload = _read_audit(audit)
        raw_entries = cast(list[Any], payload["entries"])
        if any(not isinstance(item, dict) for item in raw_entries):
            raise ValueError("invalid proof entry")
        entries = cast(list[dict[str, Any]], raw_entries)
        _assert_acyclic(entries)
        matches = [entry for entry in entries if entry.get("stage_db") == str(stage)]
        if len(matches) != 1:
            raise ValueError("no unique proof to withdraw")
        expected = [{"path": str(replacement), "sha256": replacement_hash}]
        if (
            matches[0].get("stage_sha256") != stage_hash
            or matches[0].get("replacements") != expected
        ):
            raise ValueError("proof does not match the expected stage and replacement")
        payload["entries"] = [entry for entry in entries if entry is not matches[0]]
        serialized = (
            json.dumps(json.loads(json.dumps(payload)), ensure_ascii=False, indent=2) + "\n"
        )
        fd, temp_name = tempfile.mkstemp(prefix=".superseded-", dir=audit.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as out:
                out.write(serialized)
                out.flush()
                os.fsync(out.fileno())
            os.replace(temp_name, audit)
        finally:
            if os.path.exists(temp_name):
                os.unlink(temp_name)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--withdraw", action="store_true", help="withdraw a matching single-source proof"
    )
    parser.add_argument("stage", type=Path)
    parser.add_argument("replacement", type=Path, nargs="+")
    args = parser.parse_args()
    try:
        if args.withdraw:
            if len(args.replacement) != 1:
                raise ValueError("withdrawal requires exactly one expected replacement")
            withdraw_proof(args.stage, args.replacement[0])
            print("proof withdrawn")
            return 0
        result = verify(args.stage, args.replacement)
        print(json.dumps(result.__dict__, ensure_ascii=False, sort_keys=True))
        return 0 if result.total and result.total == result.covered else 1
    except (OSError, ValueError, sqlite3.Error, json.JSONDecodeError) as exc:
        print(f"verification refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
