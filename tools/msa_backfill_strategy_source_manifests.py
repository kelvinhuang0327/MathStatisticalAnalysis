"""Rebuild source-byte manifests from verified replay records."""

from __future__ import annotations

import argparse
import hashlib
import json
import sqlite3
from collections import defaultdict
from pathlib import Path
from typing import Any, cast

ROOT = Path(__file__).resolve().parents[1]
OUTPUT_PATH = Path(
    "src/lottolab/strategies/data/recovered_strategy_source_manifests_v1.json"
)
SCHEMA_VERSION = "STRATEGY_IMPLEMENTATION_SOURCE_MANIFEST_V1"


def _object(value: object) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError("replay source record must be an object")
    return cast(dict[str, Any], value)


def _module_path(source: object) -> Path | None:
    if not isinstance(source, str) or ":" not in source:
        return None
    module, _symbol = source.split(":", 1)
    if not module.startswith("lottolab."):
        return None
    relative = Path(*module.split(".")).with_suffix(".py")
    if relative.is_absolute() or ".." in relative.parts:
        return None
    return Path("src") / relative


def build_manifest(database: Path, root: Path = ROOT) -> dict[str, Any]:
    source_db = database.expanduser().resolve(strict=True)
    connection = sqlite3.connect(f"{source_db.as_uri()}?mode=ro", uri=True)
    connection.execute("PRAGMA query_only=ON")
    try:
        rows = connection.execute(
            "SELECT run_id,manifest_json FROM replay_backfill_runs ORDER BY run_id"
        ).fetchall()
    finally:
        connection.close()

    entries: dict[tuple[str, str, str, str, str], dict[str, Any]] = {}
    run_ids_by_key: defaultdict[tuple[str, str, str, str, str], set[str]] = defaultdict(set)
    for raw_run_id, raw_manifest in rows:
        if not isinstance(raw_run_id, str) or not isinstance(raw_manifest, str):
            continue
        manifest = _object(json.loads(raw_manifest))
        lottery = manifest.get("lottery_type")
        source_records = manifest.get("strategy_sources")
        if not isinstance(lottery, str) or not isinstance(source_records, dict):
            continue
        source_records_by_id = cast(dict[str, object], source_records)
        strategies_value = manifest.get("strategies")
        strategies = (
            cast(list[object], strategies_value)
            if isinstance(strategies_value, list)
            else []
        )
        versions: dict[str, str] = {}
        for value in strategies:
            if not isinstance(value, dict):
                continue
            strategy = cast(dict[str, Any], value)
            strategy_id = strategy.get("strategy_id")
            strategy_version = strategy.get("strategy_version")
            if isinstance(strategy_id, str) and isinstance(strategy_version, str):
                versions[strategy_id] = strategy_version

        for strategy_id, raw_record in source_records_by_id.items():
            if not isinstance(raw_record, dict):
                continue
            record = cast(dict[str, Any], raw_record)
            source = record.get("source")
            source_sha256 = record.get("source_sha256")
            module_path = _module_path(source)
            if (
                strategy_id not in versions
                or module_path is None
                or not isinstance(source, str)
                or not isinstance(source_sha256, str)
                or len(source_sha256) != 64
            ):
                continue
            implementation_path = root / module_path
            if not implementation_path.is_file():
                continue
            implementation_bytes = implementation_path.read_bytes()
            computed_sha256 = hashlib.sha256(implementation_bytes).hexdigest()
            if computed_sha256 != source_sha256:
                continue
            strategy_version = versions[strategy_id]
            identity = (lottery, strategy_id, strategy_version, source, source_sha256)
            run_ids_by_key[identity].add(raw_run_id)
            entries[identity] = {
                "lottery_type": lottery,
                "strategy_id": strategy_id,
                "strategy_version": strategy_version,
                "implementation_source": source,
                "implementation_path": module_path.as_posix(),
                "byte_size": len(implementation_bytes),
                "sha256": computed_sha256,
                "replay_record_sha256": source_sha256,
                "replay_source_kind": record.get("source_kind"),
                "replay_source_identity": record.get("source_identity"),
                "catalog_provenance": record.get("catalog_provenance", []),
            }

    serialized_entries: list[dict[str, Any]] = []
    for identity in sorted(entries):
        entry = entries[identity]
        serialized_entries.append(
            {
                **entry,
                "evidence_run_ids": sorted(run_ids_by_key[identity]),
                "source_history_cutoff_status": "UNKNOWN",
            }
        )
    document: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "source_scope": "IMPLEMENTATION_BYTES_ONLY",
        "source_history_cutoff_status": "UNKNOWN_UNLESS_SEPARATELY_VERIFIED",
        "entry_count": len(serialized_entries),
        "entries": serialized_entries,
    }
    return cast(dict[str, Any], json.loads(json.dumps(document, allow_nan=False)))


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--write", action="store_true", help="write the reconstructed manifest")
    parser.add_argument("--check", action="store_true", help="verify the committed manifest")
    args = parser.parse_args()
    document = build_manifest(args.database)
    rendered = json.dumps(document, ensure_ascii=False, indent=2) + "\n"
    path = ROOT / OUTPUT_PATH
    if args.check:
        if not path.is_file() or path.read_text(encoding="utf-8") != rendered:
            print("recovered strategy source manifest is stale")
            return 1
        print(f"verified source manifest entries: {document['entry_count']}")
        return 0
    if args.write:
        path.write_text(rendered, encoding="utf-8")
        print(f"wrote source manifest entries: {document['entry_count']}")
        return 0
    print(f"reconstructable source manifest entries: {document['entry_count']}")
    for index, entry_value in enumerate(cast(list[object], document["entries"])):
        entry = _object(entry_value)
        print(
            "SHA256_RECHECK "
            f"{entry['lottery_type']} {entry['strategy_id']}@{entry['strategy_version']} "
            f"{entry['sha256']} original={entry['replay_record_sha256']}"
        )
        if index == 4:
            break
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
