#!/usr/bin/env python3
"""Preflight or issue a native live forecast with a local pre-draw witness."""

from __future__ import annotations

import argparse
import json
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict
from datetime import UTC, datetime
from pathlib import Path
from typing import cast

from lottolab.application.live_forecast_issuance import (
    issue_live_forecast_pre_draw,
    preflight_live_forecast_issuance,
)
from lottolab.domain.research_live_forecast import (
    NATIVE_STREAM,
    NATIVE_STREAM_VERSION,
    ORIGINAL_FIELDS,
    LiveForecastInput,
    canonical_json,
)
from lottolab.infrastructure.persistence.draw_schema import (
    DATABASE_FILENAME,
    LocalDataPaths,
)
from lottolab.infrastructure.persistence.project_database_paths import canonical_project_root
from lottolab.infrastructure.persistence.research_repository import SQLiteResearchRepository
from lottolab.infrastructure.persistence.research_schema import ResearchDataPaths
from lottolab.infrastructure.pre_outcome_target_operational import (
    SQLiteOfficialOutcomePresenceProbe,
)


def _mapping(value: object, label: str) -> Mapping[str, object]:
    if not isinstance(value, dict):
        raise ValueError(f"{label} must be a JSON object")
    return cast(Mapping[str, object], value)


def _read_forecast(path: Path) -> LiveForecastInput:
    try:
        source: object = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot read forecast request JSON: {exc}") from exc
    document = _mapping(source, "forecast request")
    required = {
        "request_id",
        "request_sha256",
        "source_locator",
        "target",
        "payload",
        "original",
        "missing_provenance",
    }
    if set(document) != required:
        raise ValueError("forecast request fields differ from the native v6 input contract")
    target = _mapping(document["target"], "target")
    payload = _mapping(document["payload"], "payload")
    original = _mapping(document["original"], "original")
    missing = _mapping(document["missing_provenance"], "missing_provenance")
    if set(original) != set(ORIGINAL_FIELDS):
        raise ValueError("original provenance fields differ from the native v6 contract")
    original_json: dict[str, object] = {}
    for field in ORIGINAL_FIELDS:
        value = original[field]
        if field in {"generation_started_at", "generation_finished_at"}:
            if type(value) is not str:
                raise ValueError(f"{field} must be text")
            original_json[field] = value
        else:
            _mapping(value, field)
            original_json[field] = canonical_json(value)
    for field in ("request_id", "request_sha256", "source_locator"):
        if type(document[field]) is not str:
            raise ValueError(f"{field} must be text")
    return LiveForecastInput(
        request_id=cast(str, document["request_id"]),
        request_sha256=cast(str, document["request_sha256"]),
        provenance_class="NATIVE_GENERATED",
        forecast_stream_id=NATIVE_STREAM,
        forecast_stream_version=NATIVE_STREAM_VERSION,
        target_json=canonical_json(target),
        payload_bytes=canonical_json(payload).encode("utf-8"),
        source_locator=cast(str, document["source_locator"]),
        original_execution_json=canonical_json(original_json),
        missing_provenance_json=canonical_json(missing),
    )


def _reject_formal_data_path(database: Path, project_root: Path, *, confirmed: bool) -> None:
    selected = database.resolve()
    formal_data = (project_root.resolve() / "data").resolve()
    if selected.is_relative_to(formal_data) and not confirmed:
        raise ValueError(
            "research database resolves inside formal data/; pass --confirm-formal-data-write "
            "for an explicitly authorized write"
        )


def _argument_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--forecast", type=Path, required=True, help="native v6 forecast JSON")
    parser.add_argument(
        "--draw-data-dir",
        type=Path,
        required=True,
        help="directory containing the read-only lottolab.db draw database",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", help="validate only; this is the default")
    mode.add_argument("--issue", action="store_true", help="commit one immutable research version")
    parser.add_argument(
        "--research-db",
        type=Path,
        help="explicit isolated research DB path (required with --issue; no default)",
    )
    parser.add_argument(
        "--confirm-formal-data-write",
        action="store_true",
        help="explicitly authorize a research DB path inside this project's formal data/ tree",
    )
    return parser


def main(
    argv: Sequence[str] | None = None,
    *,
    clock: Callable[[], datetime] = lambda: datetime.now(UTC),
) -> int:
    args = _argument_parser().parse_args(argv)
    try:
        if args.issue and args.research_db is None:
            raise ValueError("--issue requires an explicit --research-db path")
        if args.research_db is not None and args.issue:
            _reject_formal_data_path(
                args.research_db,
                canonical_project_root(),
                confirmed=args.confirm_formal_data_write,
            )

        forecast = _read_forecast(args.forecast)
        draw_directory = args.draw_data_dir.resolve()
        draw_paths = LocalDataPaths(draw_directory, draw_directory / DATABASE_FILENAME)
        presence_probe = SQLiteOfficialOutcomePresenceProbe(draw_paths)
        if not args.issue:
            preview = preflight_live_forecast_issuance(
                forecast,
                presence_probe=presence_probe,
                clock=clock,
            )
            print(
                json.dumps(
                    {"mode": "DRY_RUN", "write_performed": False, "preflight": asdict(preview)},
                    ensure_ascii=False,
                    sort_keys=True,
                    indent=2,
                )
            )
            return 0

        if args.research_db is None:
            raise ValueError("--issue requires an explicit --research-db path")
        research_database = args.research_db.resolve()
        repository = SQLiteResearchRepository(
            ResearchDataPaths(research_database.parent, research_database)
        )
        issued = issue_live_forecast_pre_draw(
            forecast,
            repository=repository,
            presence_probe=presence_probe,
            clock=clock,
        )
        print(
            json.dumps(
                {
                    "mode": "ISSUED",
                    "witness": asdict(issued.witness),
                },
                ensure_ascii=False,
                sort_keys=True,
                indent=2,
            )
        )
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(
            json.dumps({"mode": "REJECTED", "reason": str(exc)}, ensure_ascii=False),
            file=sys.stderr,
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
