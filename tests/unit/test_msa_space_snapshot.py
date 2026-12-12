from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from tools.msa_space_snapshot import compare_snapshots, private_size_for_path


def _require_apfs(path: Path) -> None:
    if sys.platform != "darwin":
        pytest.skip("getattrlist private-size check requires macOS APFS")

    volume_path = Path("/System/Volumes/Data")
    query_path = path.resolve()
    if os.stat(query_path).st_dev == os.stat(volume_path).st_dev:
        query_path = volume_path
    try:
        result = subprocess.run(
            ["diskutil", "info", "-plist", str(query_path)],
            check=True,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"cannot identify tmp_path filesystem with diskutil: {exc}")

    details = plistlib.loads(result.stdout)
    filesystem_type = str(details.get("FilesystemType", "")).casefold()
    if filesystem_type != "apfs":
        pytest.skip(f"tmp_path filesystem is {filesystem_type or 'unknown'}, not APFS")


def test_private_size_and_clone_are_apfs_aware(tmp_path: Path) -> None:
    _require_apfs(tmp_path)
    source = tmp_path / "private-size.bin"
    clone = tmp_path / "private-size-clone.bin"
    source.write_bytes(os.urandom(10 * 1024 * 1024))

    assert private_size_for_path(source) == 10_485_760

    try:
        subprocess.run(
            ["cp", "-c", str(source), str(clone)],
            check=True,
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        pytest.skip(f"APFS clone operation is unavailable for tmp_path: {exc}")

    assert private_size_for_path(source) == 0
    assert private_size_for_path(clone) == 0


def _item(path: str, private_bytes: int, *, is_root: bool) -> dict[str, Any]:
    return {
        "path": path,
        "kind": "directory" if is_root else "file",
        "is_root": is_root,
        "private_bytes": private_bytes,
        "logical_bytes": private_bytes,
        "errors": 0,
    }


def _snapshot(
    captured_at: str,
    available_bytes: int,
    roots: list[tuple[str, int, list[tuple[str, int]]]],
) -> dict[str, Any]:
    return {
        "captured_at": captured_at,
        "data_volume_available_bytes": available_bytes,
        "roots": [
            {
                "path": root_path,
                "errors": 0,
                "items": [
                    _item(root_path, root_size, is_root=True),
                    *[
                        _item(item_path, item_size, is_root=False)
                        for item_path, item_size in child_items
                    ],
                ],
            }
            for root_path, root_size, child_items in roots
        ],
    }


def test_diff_sorts_items_and_uses_non_overlapping_totals() -> None:
    before = _snapshot(
        "2026-12-12T09:00:00+08:00",
        1_000,
        [
            ("/a", 100, [("/a/one", 40), ("/a/two", 60)]),
            ("/b", 200, [("/b/x", 200)]),
        ],
    )
    after = _snapshot(
        "2026-12-12T09:15:00+08:00",
        900,
        [
            ("/a", 90, [("/a/one", 70), ("/a/two", 20), ("/a/new", 11)]),
            ("/b", 230, [("/b/x", 230)]),
        ],
    )

    result = compare_snapshots(before, after)

    assert [row["path"] for row in result["items"]] == [
        "/a/two",
        "/a/one",
        "/b",
        "/b/x",
        "/a/new",
        "/a",
    ]
    new_item = next(row for row in result["items"] if row["path"] == "/a/new")
    assert new_item["delta_private_bytes"] == 11
    assert result["available_decrease_bytes"] == 100
    # The parent rows /a and /b summarize children, so they are not counted again.
    assert result["private_delta_total_bytes"] == 31
    assert result["unattributed_bytes"] == 69
