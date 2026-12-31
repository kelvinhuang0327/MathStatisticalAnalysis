"""Write or inspect the separate experimental result store."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any, cast

from lottolab.infrastructure.persistence.experiment_results_store import ExperimentResultsStore


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    put = commands.add_parser("put")
    put.add_argument("--json", required=True, type=Path)
    exclusions = commands.add_parser("import-ranking-exclusions")
    exclusions.add_argument("--json", required=True, type=Path)
    exclusions.add_argument(
        "--archive-version", type=int, choices=(1, 2), default=2,
        help="2 preserves complete ranking identities (default); 1 uses the legacy, lossy key",
    )
    listing = commands.add_parser("list")
    listing.add_argument("--lottery-type")
    listing.add_argument("--window")
    args = parser.parse_args()
    store = ExperimentResultsStore()
    if args.command == "put":
        payload: Any = json.loads(args.json.read_text(encoding="utf-8"))
        records: list[Any] = cast(list[Any], payload) if isinstance(payload, list) else [payload]
        if not all(isinstance(record, dict) for record in records):
            parser.error("JSON must contain an object or an array of objects")
        try:
            store.put(records)
        except ValueError as exc:
            parser.error(str(exc))
        print(f"written: {len(records)}")
    elif args.command == "import-ranking-exclusions":
        exclusion_payload: object = json.loads(args.json.read_text(encoding="utf-8"))
        lottery_type: str | None = None
        window: str | None = None
        if isinstance(exclusion_payload, dict):
            payload_object = cast(dict[str, object], exclusion_payload)
            lottery = payload_object.get("lottery_type")
            evaluation_window = payload_object.get("window")
            lottery_type = lottery if isinstance(lottery, str) else None
            window = evaluation_window if isinstance(evaluation_window, str) else None
            exclusion_payload = payload_object.get("excluded_items")
        if exclusion_payload is not None and not isinstance(exclusion_payload, list):
            parser.error("JSON must contain an official-ranking response or exclusion array")
        records = (
            cast(list[object], exclusion_payload)
            if isinstance(exclusion_payload, list)
            else []
        )
        if any(not isinstance(record, dict) for record in records):
            parser.error("JSON must contain an official-ranking response or exclusion array")
        normalized_records: list[dict[str, Any]] = []
        for raw_record in records:
            if not isinstance(raw_record, dict):
                continue
            record = cast(dict[str, object], raw_record)
            record_lottery = record.get("lottery_type")
            record_window = record.get("evaluation_window")
            record_reason = record.get("exclusion_reason")
            if not isinstance(record_reason, str):
                record_reason = record.get("ranking_exclusion_reason")
            normalized_records.append(
                cast(
                    dict[str, Any],
                    {
                        **record,
                        "lottery_type": record_lottery or lottery_type,
                        "evaluation_window": record_window or window,
                        "exclusion_reason": record_reason,
                    },
                )
            )
        if not normalized_records:
            print("imported ranking exclusions: 0")
            return
        try:
            store.put_ranking_exclusions(normalized_records, archive_version=args.archive_version)
        except ValueError as exc:
            parser.error(str(exc))
        print(f"imported ranking exclusions: {len(records)}")
    else:
        print(json.dumps(store.list(args.lottery_type, args.window), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
