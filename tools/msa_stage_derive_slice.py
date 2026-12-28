#!/usr/bin/env python3
"""Build an auditable strategy subset stage from a complete replay stage."""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from lottolab.infrastructure.persistence.derived_replay_stage import (
    create_derived_stage_slice,
)
from lottolab.infrastructure.persistence.project_database_paths import (
    canonical_project_root,
)


def _scratch_database(value: Path, label: str) -> Path:
    path = value.expanduser()
    if not path.is_absolute() or ".." in path.parts or "\x00" in str(path):
        raise ValueError(f"{label} must be an absolute path without traversal")
    path = Path(os.path.abspath(path))
    scratch = canonical_project_root() / ".task-data" / "_scratch"
    if not path.is_relative_to(scratch) or len(path.relative_to(scratch).parts) < 2:
        raise ValueError(f"{label} must be under project .task-data/_scratch/<task>")
    if "b649" in str(path).casefold() or any(
        part.casefold() == "lotterynew" for part in path.parts
    ):
        raise ValueError(f"{label} is in a protected path")
    if any(part.is_symlink() for part in (path, *path.parents)):
        raise ValueError(f"{label} path must not contain symlinks")
    return path


def _strategy_identity(value: str) -> tuple[str, str]:
    strategy_id, marker, version = value.rpartition("@")
    if not marker or not strategy_id.strip() or not version.strip():
        raise ValueError("strategy must use STRATEGY_ID@STRATEGY_VERSION")
    return strategy_id, version


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, required=True)
    parser.add_argument("--source-run-id", required=True)
    parser.add_argument("--strategy", action="append", required=True)
    parser.add_argument("--database", type=Path, required=True)
    parser.add_argument("--task-id", required=True)
    parser.add_argument("--store-commit", required=True)
    parser.add_argument("--created-at")
    args = parser.parse_args(argv)
    try:
        source = _scratch_database(args.source, "source")
        destination = _scratch_database(args.database, "destination")
        selected = tuple(_strategy_identity(value) for value in args.strategy)
        result = create_derived_stage_slice(
            source,
            destination,
            source_run_id=args.source_run_id,
            selected_strategies=selected,
            task_id=args.task_id,
            store_commit=args.store_commit,
            created_at=args.created_at,
        )
        print(json.dumps(result, ensure_ascii=False, sort_keys=True))
        return 0
    except (OSError, ValueError) as exc:
        print(f"msa_stage_derive_slice error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
