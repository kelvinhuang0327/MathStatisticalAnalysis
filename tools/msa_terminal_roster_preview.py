#!/usr/bin/env python3
"""Preview terminal lineage candidates against an externally hashed roster.

The roster is read as original bytes and must match ``--roster-sha256`` before
it is parsed. The database is opened with SQLite ``mode=ro`` and
``PRAGMA query_only=ON``; this command only prints a JSON preview.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import re
import sqlite3
import stat
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import cast

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from lottolab.infrastructure.persistence.project_database_paths import (  # noqa: E402
    project_database_directory,
)
from tools.msa_merge_lineage_terminal import (  # noqa: E402
    plan_terminal_evidence_chains,
)

_ROSTER_FIELDS = frozenset(
    {
        "contract_id",
        "lottery_type",
        "strategy_id",
        "strategy_version",
        "dataset_identity",
        "target_draw_ids",
        "precommitted_at",
        "selection_boundary",
        "precommitted",
        "source_summary_sha256",
    }
)
_SHA256_PATTERN = re.compile(r"[0-9a-f]{64}\Z")
_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate JSON key: {key}")
        result[key] = value
    return result


def _read_regular_file(path: Path, *, label: str) -> bytes:
    try:
        descriptor = os.open(path, os.O_RDONLY | _NOFOLLOW)
    except OSError as exc:
        raise ValueError(f"{label} cannot be opened as a regular file: {exc}") from exc
    try:
        metadata = os.fstat(descriptor)
        if not stat.S_ISREG(metadata.st_mode):
            raise ValueError(f"{label} must be a regular file")
        chunks: list[bytes] = []
        while chunk := os.read(descriptor, 1024 * 1024):
            chunks.append(chunk)
        return b"".join(chunks)
    finally:
        os.close(descriptor)


def _valid_sha256(value: object) -> bool:
    return isinstance(value, str) and _SHA256_PATTERN.fullmatch(value) is not None


def load_precommitted_rosters(
    path: Path, expected_sha256: str
) -> dict[tuple[str, str, str], dict[str, object]]:
    """Verify the entire roster byte stream, then parse and validate every entry."""
    if not _valid_sha256(expected_sha256):
        raise ValueError("--roster-sha256 must be 64 lowercase hexadecimal characters")

    raw = _read_regular_file(path, label="roster")
    actual_sha256 = hashlib.sha256(raw).hexdigest()
    if actual_sha256 != expected_sha256:
        raise ValueError("roster bytes do not match external SHA-256")

    value = json.loads(raw, object_pairs_hook=_unique_object)
    if not isinstance(value, list) or not value:
        raise ValueError("roster input must be a non-empty array")

    rosters: dict[tuple[str, str, str], dict[str, object]] = {}
    for index, item in enumerate(cast(list[object], value)):
        if not isinstance(item, dict):
            raise ValueError(f"roster entry {index} must be an object")
        contract = cast(dict[str, object], item)
        if frozenset(contract) != _ROSTER_FIELDS:
            raise ValueError(f"roster entry {index} schema mismatch")
        if contract["precommitted"] is not True:
            raise ValueError(f"roster entry {index} was not precommitted")

        for field in (
            "contract_id",
            "lottery_type",
            "strategy_id",
            "strategy_version",
            "dataset_identity",
            "precommitted_at",
        ):
            field_value = contract[field]
            if not isinstance(field_value, str) or not field_value.strip():
                raise ValueError(f"roster entry {index} has invalid {field}")

        targets = contract["target_draw_ids"]
        if (
            not isinstance(targets, list)
            or not targets
            or any(
                not isinstance(target, str)
                or len(target) not in (8, 9)
                or not target.isascii()
                or not target.isdigit()
                for target in cast(list[object], targets)
            )
        ):
            raise ValueError(f"roster entry {index} has invalid target_draw_ids")
        target_ids = cast(list[str], targets)
        if len(set(target_ids)) != len(target_ids):
            raise ValueError(f"roster entry {index} has duplicate target_draw_ids")

        boundary = contract["selection_boundary"]
        if not isinstance(boundary, str) or not boundary.isascii() or not boundary.isdigit():
            raise ValueError(f"roster entry {index} has invalid selection_boundary")
        if any(int(target_id) > int(boundary) for target_id in target_ids):
            raise ValueError(f"roster entry {index} target exceeds selection_boundary")

        try:
            committed_at = dt.datetime.fromisoformat(
                cast(str, contract["precommitted_at"]).replace("Z", "+00:00")
            )
        except ValueError as exc:
            raise ValueError(f"roster entry {index} has invalid precommitted_at") from exc
        if committed_at.tzinfo is None or committed_at.utcoffset() is None:
            raise ValueError(f"roster entry {index} precommitted_at needs a timezone")

        source_digest = contract["source_summary_sha256"]
        if not _valid_sha256(source_digest):
            raise ValueError(f"roster entry {index} has invalid source_summary_sha256")
        summary = {
            name: contract[name]
            for name in _ROSTER_FIELDS
            if name not in {"precommitted", "source_summary_sha256"}
        }
        normalized_summary = json.loads(json.dumps(summary))
        encoded_summary = json.dumps(
            normalized_summary,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
        ).encode("utf-8")
        if hashlib.sha256(encoded_summary).hexdigest() != source_digest:
            raise ValueError(f"roster entry {index} source summary SHA-256 mismatch")

        key = (
            cast(str, contract["lottery_type"]),
            cast(str, contract["strategy_id"]),
            cast(str, contract["strategy_version"]),
        )
        if key in rosters:
            raise ValueError(f"duplicate roster identity: {key}")
        rosters[key] = contract
    return rosters


def _readonly_database_path(path: Path) -> Path:
    try:
        metadata = path.lstat()
    except OSError as exc:
        raise ValueError(f"database cannot be inspected: {exc}") from exc
    if stat.S_ISLNK(metadata.st_mode):
        raise ValueError("database path must not be a symlink")
    if not stat.S_ISREG(metadata.st_mode):
        raise ValueError("database must be a regular file")

    try:
        resolved = path.resolve(strict=True)
        formal_database = (project_database_directory() / "lottolab.db").resolve()
        is_formal = resolved == formal_database or (
            formal_database.exists() and os.path.samefile(resolved, formal_database)
        )
    except (OSError, RuntimeError, ValueError) as exc:
        raise ValueError(f"database path cannot be verified: {exc}") from exc
    if is_formal:
        raise ValueError("refusing to open the formal lottolab.db; supply a read-only copy")
    return resolved


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, allow_abbrev=False, prog="msa_terminal_roster_preview.py"
    )
    parser.add_argument("--db", type=Path, required=True, help="replay database copy")
    parser.add_argument(
        "--evidence-directory",
        type=Path,
        required=True,
        help="evidence directory passed to the terminal planner",
    )
    parser.add_argument("--roster", type=Path, required=True, help="precommitted roster JSON")
    parser.add_argument(
        "--roster-sha256", required=True, help="externally committed SHA-256 of the raw roster"
    )
    parser.add_argument(
        "--allow-leading-warmup",
        action="store_true",
        help="enable the planner's trusted leading warmup handling",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        rosters = load_precommitted_rosters(args.roster, args.roster_sha256)
        database = _readonly_database_path(args.db)
        connection = sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)
        try:
            connection.execute("PRAGMA query_only=ON")
            plan = plan_terminal_evidence_chains(
                connection,
                args.evidence_directory,
                allow_leading_warmup=args.allow_leading_warmup,
                independent_rosters=rosters,
            )
        finally:
            connection.close()
    except (OSError, ValueError, json.JSONDecodeError, sqlite3.Error) as exc:
        print(json.dumps({"status": "REJECTED", "reason": str(exc)}, sort_keys=True))
        return 2

    print(
        json.dumps(
            {
                "status": "PASS",
                "candidates": len(plan.candidates),
                "skipped": len(plan.skipped),
                "skipped_reasons": [item.reason for item in plan.skipped],
            },
            sort_keys=True,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
