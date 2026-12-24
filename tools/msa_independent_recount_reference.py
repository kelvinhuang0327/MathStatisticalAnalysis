#!/usr/bin/env python3
"""Emit official full-window ranking totals in a separate read-only process."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any, cast

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lottolab.application.holdout.promotion import load_selection_ends
from tools import msa_main_freshness
from tools.msa_stage_rank_preview import preview_database


def reference_payload(
    database: Path, cutoff_config: Path | None, include_ranking: bool
) -> dict[str, Any]:
    selection_ends = load_selection_ends(cutoff_config) if cutoff_config else load_selection_ends()
    payload: dict[str, Any] = {
        "cutoffs": {lottery: int(draw_id) for lottery, draw_id in selection_ends.items()}
    }
    if not include_ranking:
        return payload
    preview = preview_database(database, include_recount_reference=True)
    rows = preview.get("recount_reference_rows")
    if not isinstance(rows, list):
        raise ValueError("official ranking preview omitted reference rows")
    payload["rows"] = [
        cast(dict[str, Any], item) for item in cast(list[object], rows) if isinstance(item, dict)
    ]
    return payload


def main(argv: list[str] | None = None) -> int:
    version_status = msa_main_freshness.check_official_tool_version(
        "msa_independent_recount_reference", argv, tool_path=Path(__file__)
    )
    if version_status:
        return version_status
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--database", required=True, type=Path)
    parser.add_argument("--output-json", required=True, type=Path)
    parser.add_argument("--cutoff-config", type=Path)
    parser.add_argument("--include-ranking", action="store_true")
    args = parser.parse_args(argv)
    try:
        database = args.database.resolve(strict=True)
        if not database.is_file():
            raise ValueError("database path is not a file")
        payload = reference_payload(database, args.cutoff_config, args.include_ranking)
        payload["schema_version"] = 1
        payload["database"] = str(database)
        serialized = json.dumps(
            json.loads(json.dumps(payload, ensure_ascii=False, allow_nan=False)),
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
        args.output_json.parent.mkdir(parents=True, exist_ok=True)
        args.output_json.write_text(serialized, encoding="utf-8")
        print(f"official_rows={len(payload.get('rows', []))}")
        return 0
    except Exception as exc:
        print(f"official reference failed: {type(exc).__name__}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
