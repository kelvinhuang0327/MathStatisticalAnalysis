"""Folders the product reads outside the project must be in tools/protected_paths.txt.

msa_delete also protects absolute path literals it finds in src/lottolab and tools,
but a folder joined by name onto a container root such as
/Users/kelvin/VibeCoding-WorkSpace/.task-data/ is invisible to that scan, and a
literal drops out of it as soon as its code changes. The fixed list is the stable
layer, so these tests derive what it must cover from the code that reads the folders.
"""

from __future__ import annotations

import json
from collections.abc import Iterable, Mapping
from pathlib import Path
from typing import cast

import pytest

from lottolab.infrastructure.persistence.project_database_paths import (
    DATABASE_CONFIG_FILENAME,
    project_database_directory,
)
from lottolab.interfaces.api import research_backtest_events, research_backtests
from lottolab.interfaces.cli import replay_backfill

REPO = Path(__file__).resolve().parents[2]
PROTECTED_FILE = REPO / "tools" / "protected_paths.txt"
WORKSPACE_TASK_DATA = Path("/Users/kelvin/VibeCoding-WorkSpace/.task-data")


def _fixed_protected_paths() -> list[Path]:
    paths: list[Path] = []
    for raw_line in PROTECTED_FILE.read_text(encoding="utf-8").splitlines():
        value = raw_line.strip()
        if value and not value.startswith("#") and Path(value).is_absolute():
            paths.append(Path(value))
    return paths


def _uncovered(required: list[Path]) -> list[Path]:
    """Required paths with no fixed entry equal to them or above them."""
    fixed = _fixed_protected_paths()
    return [
        path
        for path in required
        if not any(path == entry or entry in path.parents for entry in fixed)
    ]


def _pinned_paths(table: Mapping[str, Mapping[str, object]]) -> list[Path]:
    paths: list[Path] = []
    for label, entry in table.items():
        value = entry["path"]
        assert isinstance(value, str), label
        paths.append(Path(value))
    return paths


def test_known_research_artifact_folders_are_fixed_protected() -> None:
    source = Path(replay_backfill.__file__).read_text(encoding="utf-8")
    assert f'task_root = Path("{WORKSPACE_TASK_DATA}")' in source, (
        "replay_backfill no longer joins research artifacts onto the workspace .task-data;"
        " update WORKSPACE_TASK_DATA here and the entries in tools/protected_paths.txt"
    )
    artifacts = replay_backfill._KNOWN_RESEARCH_ARTIFACTS  # pyright: ignore[reportPrivateUsage]
    required = [WORKSPACE_TASK_DATA / artifact[0] for artifact in artifacts]

    assert required
    assert _uncovered(required) == []


def test_research_backtest_pinned_sources_are_fixed_protected() -> None:
    required = [
        research_backtests.DEFAULT_MANIFEST_PATH,
        *_pinned_paths(research_backtests.PINNED_SOURCE_FILES),
        *_pinned_paths(research_backtests.PINNED_SOURCE_RECEIPTS),
    ]

    assert _uncovered(required) == []


def test_research_backtest_event_sources_are_fixed_protected() -> None:
    required = [
        research_backtest_events.BASE_EVENTS_PATH,
        research_backtest_events.VARIANT_EVENTS_PATH,
    ]

    assert _uncovered(required) == []


def _absolute_strings(value: object) -> list[Path]:
    items: Iterable[object]
    if isinstance(value, str):
        return [Path(value)] if value.startswith("/") else []
    if isinstance(value, dict):
        items = cast(dict[str, object], value).values()
    elif isinstance(value, list):
        items = cast(list[object], value)
    else:
        return []
    return [path for item in items for path in _absolute_strings(item)]


def test_registered_database_locations_are_fixed_protected() -> None:
    directory = project_database_directory()
    config_path = directory / DATABASE_CONFIG_FILENAME
    if not config_path.is_file():
        pytest.skip(f"{config_path} exists only on the Owner's machine")
    parsed: object = json.loads(config_path.read_text(encoding="utf-8"))
    assert isinstance(parsed, dict)
    config = cast(dict[str, object], parsed)
    read_databases = config.get("read_databases", {})
    writable_databases = config.get("writable_databases", [])
    assert isinstance(read_databases, dict)
    assert isinstance(writable_databases, list)
    names: list[object] = [
        *cast(dict[str, object], read_databases).values(),
        *cast(list[object], writable_databases),
    ]
    required = [
        directory,
        *(directory / name for name in names if isinstance(name, str) and not name.startswith("/")),
        *_absolute_strings(config),
    ]

    assert _uncovered(required) == []


def test_coverage_check_rejects_a_folder_with_no_fixed_entry() -> None:
    unlisted = WORKSPACE_TASK_DATA / "NUMBER2_UNLISTED_FOLDER_FOR_TEST_R1"

    assert _uncovered([unlisted]) == [unlisted]
