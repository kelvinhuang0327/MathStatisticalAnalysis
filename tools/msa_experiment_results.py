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
    else:
        print(json.dumps(store.list(args.lottery_type, args.window), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
